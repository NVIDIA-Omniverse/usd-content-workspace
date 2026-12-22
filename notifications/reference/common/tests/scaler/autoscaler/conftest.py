# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import datetime
import logging
import time
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from notification_common.scaler import autoscaler as autoscaler_module
from notification_common.scaler.autoscaler import Autoscaler
from notification_common.scaler.k8s_client import PodInfo
from notification_common.scaler.metrics_client import ChannelPoolMetrics
from notification_common.scaler.scaler_settings import scaler_settings

# Default capacity for test pods
DEFAULT_POD_CAPACITY = 100

# A fleet wide enough to model any availability these tests need without a pod
# reporting more channels in use than it has.
FLEET_POD_COUNT = 5

# Replica count for tests that do not care about the exact number: it sits
# strictly between scaler_min_replicas and scaler_max_replicas as mock_settings
# patches them, so neither replica guard can decide their outcome.
FLEET_REPLICAS = 5

# Availability on the single pod that would be deleted first, as the direct
# _try_scale_down callers report it.
MAX_AVAILABLE_PER_POD = 80

# Frozen-clock spacing between polls in the iteration-driven window tests.
POLL_STEP_SECONDS = 5

# Trailing window for the iteration-driven tests, patched down from the
# mock_settings value purely so a test can poll across it in a few ticks. The
# landed window is time-pruned in SECONDS, not bounded by a sample count, so
# shortening it changes nothing but how much frozen time a test has to cover.
SHORT_WINDOW_SECONDS = 30

# A floor ABOVE the ceiling: the misconfiguration the effective-floor clamp and
# the startup warning both exist for. Upward enforcement stops at the ceiling.
INVERTED_FLOOR = 5
INVERTED_CEILING = 3


def make_pod_info(pod_num: int, ready: bool = True, phase: str = "Running") -> PodInfo:
    """Create a PodInfo for testing with consistent naming convention."""
    return PodInfo(f"pod-{pod_num}", f"10.0.0.{pod_num}", ready, phase)


def make_metrics(
    pod_num: int, channels_in_use: int, channels_total: int = DEFAULT_POD_CAPACITY
) -> ChannelPoolMetrics:
    """Create ChannelPoolMetrics for testing with consistent naming convention."""
    utilization = int((channels_in_use / channels_total) * 100) if channels_total else 0
    return ChannelPoolMetrics(
        f"pod-{pod_num}",
        f"10.0.0.{pod_num}",
        utilization,
        channels_in_use,
        channels_total,
    )


def scale_down_threshold(pod_capacity: int = DEFAULT_POD_CAPACITY) -> int:
    """The deadband a decision has to clear before a pod may be given back."""
    return scaler_settings.scaler_min_available_capacity + pod_capacity


def starved_available() -> int:
    """Availability low enough to demand a scale-up."""
    return scaler_settings.scaler_min_available_capacity - 1


def busy_available() -> int:
    """
    Availability while load is high.

    Above the scale-up trigger and far below the scale-down deadband, so
    neither branch of the decision acts on it.
    """
    return scaler_settings.scaler_min_available_capacity + 1


def idle_available(pod_capacity: int = DEFAULT_POD_CAPACITY) -> int:
    """Availability once the load has gone away: comfortably scale-down eligible."""
    return scale_down_threshold(pod_capacity) + pod_capacity


def make_fleet_metrics(
    total_available: int,
    pod_count: int = FLEET_POD_COUNT,
    capacity: int = DEFAULT_POD_CAPACITY,
) -> list[ChannelPoolMetrics]:
    """
    Build a fleet whose per-pod availabilities sum to ``total_available``.

    Every pod reports the same ``channels_total``, so ``pod_capacity`` -- and
    with it the scale-down deadband -- stays put across a whole scenario while
    only the availability moves.

    :param total_available: The total availability the fleet should report
    :param pod_count: How many pods report
    :param capacity: Channels each pod reports as its total
    :return: Metrics for the whole fleet
    """
    in_use = pod_count * capacity - total_available
    base, remainder = divmod(in_use, pod_count)
    return [
        make_metrics(index + 1, base + (1 if index < remainder else 0), capacity)
        for index in range(pod_count)
    ]


def capacity_reason(total_available: int | None = None) -> str:
    """
    The reason the capacity-pressure branch hands ``_try_scale_up``.

    ``_try_scale_up`` renders whatever reason it is given verbatim and checks
    none of it, so a direct caller has to supply one. This is the string the
    landed capacity branch supplies, kept in one place so the direct callers
    below stay honest about which condition they are standing in for.

    :param total_available: The availability the caller observed, defaulting to
        one low enough to have tripped the branch
    :return: The reason string
    """
    available = starved_available() if total_available is None else total_available
    return (
        f"available {available} < min {scaler_settings.scaler_min_available_capacity}"
    )


async def attempt_scale_down(
    autoscaler: Autoscaler,
    now: float,
    available: int | None = None,
    starting_pods: int = 0,
    current_replicas: int = FLEET_REPLICAS,
) -> None:
    """
    Attempt a scale-down whose only possible refusals are the guards inside
    ``_try_scale_down``.

    The windowed and instantaneous readings are the same scale-down-eligible
    value, and the replica count is above the minimum, so whether
    ``scale_deployment`` is called is decided purely by the guards.

    :param autoscaler: The instance to scale down
    :param now: The timestamp the guards are evaluated against
    :param available: The availability to report, defaulting to a comfortably
        scale-down-eligible one
    :param starting_pods: Pods still starting up
    :param current_replicas: The replica count to scale down from
    """
    available = idle_available() if available is None else available
    # noinspection PyProtectedMember
    await autoscaler._try_scale_down(
        now,
        current_replicas=current_replicas,
        windowed_available=available,
        total_available=available,
        pod_capacity=DEFAULT_POD_CAPACITY,
        max_available=MAX_AVAILABLE_PER_POD,
        starting_pods=starting_pods,
    )


def expire_cooldowns(autoscaler: Autoscaler, now: float | None = None) -> None:
    """
    Back-date every time-based scale-down guard so it reads as long elapsed.

    A freshly constructed Autoscaler arms its scale-down cooldown AND its
    post-scale-up stabilization anchor from process start, so tests that
    exercise a later guard have to move past both first, otherwise they pass
    (or fail) because of a guard they never meant to test. Every offset is
    derived from the currently configured durations rather than from literals
    so they survive changes to the defaults or to the values ``mock_settings``
    patches in.

    :param autoscaler: The instance whose guards should read as elapsed
    :param now: The timestamp the test will pass to the guard under test;
        defaults to the current time
    """
    reference = time.time() if now is None else now
    # noinspection PyProtectedMember
    autoscaler._last_scale_up_time = (
        reference - scaler_settings.scaler_scale_up_cooldown_seconds - 1
    )
    # noinspection PyProtectedMember
    autoscaler._last_scale_down_time = (
        reference - scaler_settings.scaler_scale_down_cooldown_seconds - 1
    )
    # noinspection PyProtectedMember
    autoscaler._scale_up_stabilization_anchor = (
        reference - scaler_settings.scaler_post_scale_up_stabilization_seconds - 1
    )


@pytest.fixture
def autoscaler():
    return Autoscaler()


@pytest_asyncio.fixture
async def cleanup_autoscaler(autoscaler):
    yield
    # noinspection PyProtectedMember
    await autoscaler._cleanup()


@pytest_asyncio.fixture
async def new_autoscaler():
    """
    Factory for Autoscalers constructed inside the test body.

    Tests that pin construction-time state need the instance built after their
    time control is active, which the shared ``autoscaler`` fixture cannot
    guarantee. Every instance handed out is cleaned up on teardown, to
    match the ``cleanup_autoscaler`` convention.
    """
    created: list[Autoscaler] = []

    def _new_autoscaler() -> Autoscaler:
        instance = Autoscaler()
        created.append(instance)
        return instance

    yield _new_autoscaler

    for instance in created:
        # noinspection PyProtectedMember
        await instance._cleanup()


@pytest.fixture
def mock_settings(mocker):
    """Fixture to mock scaler settings."""
    mocker.patch.object(scaler_settings, "scaler_target_deployment", "test-deployment")
    mocker.patch.object(scaler_settings, "scaler_target_namespace", "test-namespace")
    mocker.patch.object(scaler_settings, "scaler_min_available_capacity", 30)
    mocker.patch.object(scaler_settings, "scaler_min_replicas", 1)
    mocker.patch.object(scaler_settings, "scaler_max_replicas", 10)
    mocker.patch.object(scaler_settings, "scaler_scale_up_cooldown_seconds", 10)
    mocker.patch.object(scaler_settings, "scaler_scale_down_cooldown_seconds", 300)
    mocker.patch.object(scaler_settings, "scaler_scale_down_window_seconds", 300)
    mocker.patch.object(
        scaler_settings, "scaler_post_scale_up_stabilization_seconds", 600
    )
    mocker.patch.object(scaler_settings, "scaler_target_label_selector", "app=test")


@pytest.fixture
def inverted_replica_bounds(mocker, mock_settings) -> tuple[int, int]:
    """
    Configure a replica floor above the replica ceiling.

    :return: The configured ``(min_replicas, max_replicas)`` pair
    """
    mocker.patch.object(scaler_settings, "scaler_min_replicas", INVERTED_FLOOR)
    mocker.patch.object(scaler_settings, "scaler_max_replicas", INVERTED_CEILING)
    return INVERTED_FLOOR, INVERTED_CEILING


@pytest.fixture
def short_scale_down_window(mocker, mock_settings) -> int:
    """
    Shrink the trailing window so a test can poll across it in a few ticks.

    :return: The window length now in effect, in seconds
    """
    mocker.patch.object(
        scaler_settings, "scaler_scale_down_window_seconds", SHORT_WINDOW_SECONDS
    )
    return scaler_settings.scaler_scale_down_window_seconds


class _PollDriver:
    """
    Drives real ``_scaling_iteration`` polls against a mocked cluster.

    The window is only exercised end to end through ``_scaling_iteration``:
    that is where the sample is recorded and where the resulting minimum is
    handed to the decision. Tests that want the window itself under test
    therefore drive whole polls rather than calling the decision directly.
    """

    def __init__(self, autoscaler, mocker, freezer, replicas):
        self._autoscaler = autoscaler
        self._freezer = freezer
        self.scale_deployment = AsyncMock()
        self._metrics = AsyncMock(return_value=[])
        self._list_pods = AsyncMock(return_value=[])
        mocker.patch.object(autoscaler, "_collect_metrics", self._metrics)
        mocker.patch.object(autoscaler, "_update_pod_deletion_costs", AsyncMock())
        mocker.patch.object(autoscaler._k8s_client, "list_pods", self._list_pods)
        mocker.patch.object(
            autoscaler._k8s_client,
            "get_deployment_replicas",
            AsyncMock(return_value=replicas),
        )
        mocker.patch.object(
            autoscaler._k8s_client, "scale_deployment", self.scale_deployment
        )

    def advance(self, seconds: float) -> None:
        """Move the frozen clock forward."""
        self._freezer.tick(datetime.timedelta(seconds=seconds))

    async def poll(
        self, total_available: int, pod_count: int = FLEET_POD_COUNT
    ) -> None:
        """
        Run one real polling iteration observing ``total_available``.

        :param total_available: The availability the fleet reports this poll
        :param pod_count: How many pods report this poll. Defaults to the
            package-wide fleet size; a scenario that wants the reporting fleet to
            disagree with the deployment's spec.replicas -- which is what tells
            a decision keyed on spec.replicas from one keyed on reporters --
            passes its own.
        """
        metrics = make_fleet_metrics(total_available, pod_count)
        self._metrics.return_value = metrics
        self._list_pods.return_value = [
            make_pod_info(index + 1) for index in range(len(metrics))
        ]
        # noinspection PyProtectedMember
        await self._autoscaler._scaling_iteration()

    async def poll_for(
        self, total_available: int, duration: float, clear_gates: bool = False
    ) -> None:
        """
        Poll every ``POLL_STEP_SECONDS`` of frozen time for ``duration``.

        :param total_available: The availability the fleet reports throughout
        :param duration: How much frozen time to cover
        :param clear_gates: Back-date the cooldown and stabilization guards
            before every poll, leaving the trailing window as the only thing
            that can still refuse a scale-down
        """
        for _ in range(int(duration // POLL_STEP_SECONDS)):
            self.advance(POLL_STEP_SECONDS)
            if clear_gates:
                expire_cooldowns(self._autoscaler)
            await self.poll(total_available)

    async def poll_no_metrics(self) -> None:
        """
        Run one real iteration that reaches the "no metrics" early return.

        One Running pod is listed so the first early return ("no running
        pods") is cleared, but ``_collect_metrics`` yields nothing, so the
        iteration hits the second early return and -- by contract -- records
        no window sample.
        """
        self._list_pods.return_value = [make_pod_info(1)]
        self._metrics.return_value = []
        # noinspection PyProtectedMember
        await self._autoscaler._scaling_iteration()

    async def poll_no_running_pods(self) -> None:
        """
        Run one real iteration that reaches the "no running pods" early return.

        With no pods listed at all the iteration returns before it ever
        collects metrics or computes capacity, and -- by contract -- records
        no window sample.
        """
        self._list_pods.return_value = []
        # noinspection PyProtectedMember
        await self._autoscaler._scaling_iteration()


@pytest.fixture
def poll_driver(mocker):
    """
    Factory binding an Autoscaler to a mocked cluster and a frozen clock.

    Taking the instance as an argument rather than producing one keeps
    construction inside the test body, where the clock is already frozen --
    ``_process_start_time`` is captured in ``__init__`` and several tests turn
    on what it was.
    """

    def _poll_driver(autoscaler, freezer, replicas: int = FLEET_REPLICAS):
        return _PollDriver(autoscaler, mocker, freezer, replicas)

    return _poll_driver


@pytest.fixture
def autoscaler_info_logs(real_get_logger, caplog):
    """
    Make the INFO records logged under the autoscaler's logger name visible to
    caplog.

    ``autoscaler.py`` and its two mixin modules log under that one name, so
    this covers every record an ``Autoscaler`` emits.

    ``real_get_logger`` puts the stdlib ``logging.getLogger`` back, which caplog
    needs both to install its handler on the real root and to restore, on
    teardown, the level ``set_level`` raises here.
    """
    caplog.set_level(logging.INFO, logger=autoscaler_module.logger.name)
    return caplog


def logged_lines(logs) -> list[tuple[str, str]]:
    """
    The records logged under the autoscaler's logger name, level and message.

    Other loggers can emit during a test, so the records are filtered by
    logger name; comparing the whole list is then a statement about everything
    the autoscaler said, not just about one line being present.

    :param logs: The caplog fixture (usually via ``autoscaler_info_logs``)
    :return: ``(levelname, message)`` pairs, oldest first
    """
    return [
        (record.levelname, record.message)
        for record in logs.records
        if record.name == autoscaler_module.logger.name
    ]

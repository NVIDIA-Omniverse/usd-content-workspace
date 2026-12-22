# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import time
from unittest.mock import AsyncMock

import pytest

from notification_common.scaler.autoscaler import Autoscaler
from notification_common.scaler.scaler_settings import scaler_settings
from tests.scaler.autoscaler.conftest import (
    DEFAULT_POD_CAPACITY,
    MAX_AVAILABLE_PER_POD,
    attempt_scale_down,
    busy_available,
    expire_cooldowns,
    idle_available,
    logged_lines,
    starved_available,
)

# The replica floor the floor tests enforce, patched UP from the 1 that
# mock_settings pins so a fleet has somewhere to sit below it. Kept well under
# the patched max_replicas (10) so the ceiling is never the reason.
FLOOR_REPLICAS = 3


async def make_a_decision(
    autoscaler: Autoscaler,
    now: float,
    *,
    current_replicas: int,
    total_available: int,
    starting_pods: int = 0,
) -> None:
    """
    Run the real decision on a fleet described by two numbers.

    The windowed reading is the instantaneous one, so smoothing is neither the
    reason a branch fired nor the reason one did not, and ``pod_capacity`` is
    the fleet-wide constant every other test in this package uses, which fixes
    the scale-down deadband at ``min_capacity + DEFAULT_POD_CAPACITY``.

    :param autoscaler: The instance to decide on
    :param now: The timestamp the guards are evaluated against
    :param current_replicas: The deployment's spec.replicas, as
        ``get_deployment_replicas`` would report it
    :param total_available: The availability the fleet reports this iteration
    :param starting_pods: Pods still starting up
    """
    # noinspection PyProtectedMember
    await autoscaler._make_scaling_decision(
        now=now,
        total_available=total_available,
        windowed_available=total_available,
        pod_capacity=DEFAULT_POD_CAPACITY,
        max_available=MAX_AVAILABLE_PER_POD,
        current_replicas=current_replicas,
        starting_pods=starting_pods,
    )


@pytest.fixture
def floor_settings(mocker, mock_settings) -> int:
    """
    Raise the replica floor above where the floor tests place the fleet.

    ``mock_settings`` pins ``scaler_min_replicas`` to 1, and no fleet in this
    file sits below 1, so the floor branch is unreachable under it alone.
    Patched after it, so this is the value in force.

    :return: The floor now configured
    """
    mocker.patch.object(scaler_settings, "scaler_min_replicas", FLOOR_REPLICAS)
    return scaler_settings.scaler_min_replicas


@pytest.mark.asyncio
class TestMinReplicasFloor:
    """
    Pins the replica floor as a floor in BOTH directions.

    ``scaler_min_replicas`` used to be enforced only as a clamp inside
    ``_try_scale_down``, so nothing ever RAISED a fleet that was already below
    it. A deployment whose chart omits ``spec.replicas`` -- so that a helm
    upgrade cannot fight the autoscaler -- starts at the Kubernetes default of
    1, and a fleet that never sees load has no capacity pressure to climb from:
    in dev the fleet climbed 1 -> 2 under the capacity trigger and then rested
    at 2, one pod below a configured ``minReplicas: 3``, because 2 pods'
    availability cleared the scale-up threshold while still sitting inside the
    scale-down deadband.

    The landed rule is a second scale-up condition, ``current_replicas <
    min(min_replicas, max_replicas)``, tested after capacity pressure and
    taking the same action through the same ``_try_scale_up`` -- so every
    existing scale-up gate applies to it unchanged.

    These tests drive the real ``_make_scaling_decision`` and assert on the
    ``scale_deployment`` call the fleet would actually see, rather than on
    which private helper was reached. ``floor_settings`` patches the floor up
    from the 1 ``mock_settings`` pins, which is what makes the branch
    reachable at all.

    Not duplicated here: that an early-returning iteration records no window
    sample, which ``TestScalingIterationEarlyReturnRecordsNoSample`` already
    pins independently of the floor.
    """

    async def test_a_below_floor_fleet_is_raised_by_one(
        self, autoscaler, mocker, floor_settings, cleanup_autoscaler
    ):
        # The dev observation, in direct-argument form: an idle fleet one pod
        # below the floor, with availability so far above the reserve that the
        # capacity trigger will never fire for it. It is even scale-DOWN
        # eligible on this reading (230 >= the 130 deadband), so the floor
        # branch has to claim the iteration ahead of the scale-down chain.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)

        await make_a_decision(
            autoscaler,
            time.time(),
            current_replicas=FLOOR_REPLICAS - 1,
            total_available=idle_available(),
        )

        mock_scale.assert_called_once_with(
            namespace="test-namespace",
            deployment_name="test-deployment",
            replicas=FLOOR_REPLICAS,
        )

    async def test_a_fleet_at_the_floor_is_not_scaled_in_either_direction(
        self, autoscaler, mocker, floor_settings, cleanup_autoscaler
    ):
        # The resting point the fix has to converge to. Every time-based
        # scale-down guard is elapsed first, so the min-replicas clamp is the
        # only thing left refusing the (otherwise eligible) scale-down, and the
        # floor branch is the only thing that could wrongly add a pod.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        now = time.time()
        expire_cooldowns(autoscaler, now)

        await make_a_decision(
            autoscaler,
            now,
            current_replicas=FLOOR_REPLICAS,
            total_available=idle_available(),
        )

        mock_scale.assert_not_called()

    async def test_a_fleet_above_the_floor_with_no_pressure_is_left_alone(
        self, autoscaler, mocker, floor_settings, cleanup_autoscaler
    ):
        # The branch is inert everywhere it has no business acting: above the
        # floor, above the scale-up threshold, below the scale-down deadband.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)

        await make_a_decision(
            autoscaler,
            time.time(),
            current_replicas=FLOOR_REPLICAS + 1,
            total_available=busy_available(),
        )

        mock_scale.assert_not_called()

    async def test_a_starting_pod_holds_the_floor_scale_up_off(
        self, autoscaler, mocker, floor_settings, cleanup_autoscaler
    ):
        # The floor goes through _try_scale_up, so it inherits that gate: a
        # floor that scaled past a booting pod would add the fleet's whole
        # deficit in one poll interval.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)

        await make_a_decision(
            autoscaler,
            time.time(),
            current_replicas=FLOOR_REPLICAS - 1,
            total_available=busy_available(),
            starting_pods=1,
        )

        mock_scale.assert_not_called()

    async def test_the_starting_pod_refusal_is_logged_as_a_skipped_scale_up(
        self,
        autoscaler,
        mocker,
        floor_settings,
        cleanup_autoscaler,
        autoscaler_info_logs,
    ):
        # The refusal is the same one the capacity path emits, so "why is the
        # fleet still below minReplicas" is answerable from the existing line.
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", AsyncMock())
        autoscaler_info_logs.clear()

        await make_a_decision(
            autoscaler,
            time.time(),
            current_replicas=FLOOR_REPLICAS - 1,
            total_available=busy_available(),
            starting_pods=1,
        )

        assert logged_lines(autoscaler_info_logs) == [
            ("INFO", "Skipping scale-up: 1 pod(s) still starting")
        ]

    async def test_the_scale_up_cooldown_holds_the_floor_scale_up_off(
        self, autoscaler, mocker, floor_settings, cleanup_autoscaler
    ):
        # The other inherited gate. A fleet two pods below the floor climbs one
        # cooldown at a time, exactly as a fleet under capacity pressure does.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        now = time.time()
        autoscaler._last_scale_up_time = now

        await make_a_decision(
            autoscaler,
            now,
            current_replicas=FLOOR_REPLICAS - 1,
            total_available=busy_available(),
        )

        mock_scale.assert_not_called()

    async def test_a_floor_above_the_ceiling_is_enforced_at_the_ceiling(
        self, autoscaler, mocker, inverted_replica_bounds, cleanup_autoscaler
    ):
        # min 5 > max 3: the enforced floor is the ceiling, so a fleet below it
        # still gets raised -- the misconfiguration costs no capacity.
        floor, ceiling = inverted_replica_bounds
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)

        await make_a_decision(
            autoscaler,
            time.time(),
            current_replicas=ceiling - 1,
            total_available=busy_available(),
        )

        mock_scale.assert_called_once_with(
            namespace="test-namespace",
            deployment_name="test-deployment",
            replicas=ceiling,
        )

    async def test_a_fleet_at_the_ceiling_below_the_floor_does_not_scale(
        self, autoscaler, mocker, inverted_replica_bounds, cleanup_autoscaler
    ):
        # Where such a fleet comes to rest: at the ceiling, still nominally
        # below the configured floor, asking for nothing further.
        floor, ceiling = inverted_replica_bounds
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)

        await make_a_decision(
            autoscaler,
            time.time(),
            current_replicas=ceiling,
            total_available=busy_available(),
        )

        mock_scale.assert_not_called()

    async def test_a_fleet_at_the_ceiling_below_the_floor_does_not_warn_each_poll(
        self,
        autoscaler,
        mocker,
        inverted_replica_bounds,
        cleanup_autoscaler,
        real_get_logger,
        caplog,
    ):
        # Why the floor is clamped to the ceiling rather than left to
        # _try_scale_up's max check: an unclamped floor would reach that check
        # on EVERY poll for the life of the process and log its WARNING every
        # time. The startup banner names the misconfiguration once instead.
        floor, ceiling = inverted_replica_bounds
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", AsyncMock())
        caplog.clear()

        await make_a_decision(
            autoscaler,
            time.time(),
            current_replicas=ceiling,
            total_available=busy_available(),
        )

        # A negative assertion also passes when nothing is captured, so it
        # depends on real_get_logger for its meaning.
        assert "Already at max replicas" not in caplog.text

    async def test_the_floor_scale_up_line_names_the_floor(
        self,
        autoscaler,
        mocker,
        floor_settings,
        cleanup_autoscaler,
        autoscaler_info_logs,
    ):
        # An operator reading Loki has to be able to tell a floor scale-up from
        # a capacity one: the line must not claim a capacity shortfall that did
        # not happen -- this fleet has 230 available against a minimum of 30.
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", AsyncMock())
        available = idle_available()
        autoscaler_info_logs.clear()

        await make_a_decision(
            autoscaler,
            time.time(),
            current_replicas=FLOOR_REPLICAS - 1,
            total_available=available,
        )

        assert logged_lines(autoscaler_info_logs) == [
            (
                "INFO",
                f"SCALE UP: {FLOOR_REPLICAS - 1} -> {FLOOR_REPLICAS} "
                f"(below min replicas {FLOOR_REPLICAS} (available {available}))",
            )
        ]

    async def test_the_capacity_pressure_line_is_byte_identical_to_before(
        self,
        autoscaler,
        mocker,
        floor_settings,
        cleanup_autoscaler,
        autoscaler_info_logs,
    ):
        # Moving the reason into a parameter must not have changed the line
        # that operators' existing Loki queries already match on. The expected
        # string is spelled out in the pre-change f-string's own form rather
        # than built from capacity_reason(), so a drift in the rendered text
        # fails here instead of moving silently with the helper.
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", AsyncMock())
        available = starved_available()
        min_capacity = scaler_settings.scaler_min_available_capacity
        autoscaler_info_logs.clear()

        await make_a_decision(
            autoscaler,
            time.time(),
            current_replicas=FLOOR_REPLICAS + 1,
            total_available=available,
        )

        assert logged_lines(autoscaler_info_logs) == [
            (
                "INFO",
                f"SCALE UP: {FLOOR_REPLICAS + 1} -> {FLOOR_REPLICAS + 2} "
                f"(available {available} < min {min_capacity})",
            )
        ]

    async def test_capacity_pressure_is_the_reason_when_both_conditions_hold(
        self,
        autoscaler,
        mocker,
        floor_settings,
        cleanup_autoscaler,
        autoscaler_info_logs,
    ):
        # Both branches would add exactly one pod, so the only thing their
        # order decides is which reason the operator gets -- and a fleet that
        # is both starved and below the floor is starved first.
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", AsyncMock())
        available = starved_available()
        min_capacity = scaler_settings.scaler_min_available_capacity
        autoscaler_info_logs.clear()

        await make_a_decision(
            autoscaler,
            time.time(),
            current_replicas=FLOOR_REPLICAS - 1,
            total_available=available,
        )

        assert logged_lines(autoscaler_info_logs) == [
            (
                "INFO",
                f"SCALE UP: {FLOOR_REPLICAS - 1} -> {FLOOR_REPLICAS} "
                f"(available {available} < min {min_capacity})",
            )
        ]

    async def test_the_floor_outranks_the_unknown_pod_capacity_suppression(
        self,
        autoscaler,
        mocker,
        floor_settings,
        cleanup_autoscaler,
        autoscaler_info_logs,
    ):
        # The other branch the floor was inserted ahead of. A pod_capacity of 0
        # means no reporter published a usable capacity, which normally answers
        # the iteration with a scale-down suppression WARNING -- but a fleet
        # below the floor is one the floor branch claims first, and it needs no
        # capacity reading of its own to do so. Reached only by a direct call:
        # _calculate_capacity cannot produce a (pod_capacity=0, total_available
        # >= min_capacity) pair. Comparing the whole line list is what pins the
        # WARNING's absence, not just the SCALE UP's presence.
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", AsyncMock())
        available = busy_available()
        autoscaler_info_logs.clear()

        # noinspection PyProtectedMember
        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=available,
            windowed_available=available,
            pod_capacity=0,
            max_available=MAX_AVAILABLE_PER_POD,
            current_replicas=FLOOR_REPLICAS - 1,
            starting_pods=0,
        )

        assert logged_lines(autoscaler_info_logs) == [
            (
                "INFO",
                f"SCALE UP: {FLOOR_REPLICAS - 1} -> {FLOOR_REPLICAS} "
                f"(below min replicas {FLOOR_REPLICAS} (available {available}))",
            )
        ]

    async def test_a_floor_scale_up_consumes_the_scale_up_cooldown(
        self, autoscaler, mocker, floor_settings, cleanup_autoscaler
    ):
        # A floor scale-up is a scale-up: it stamps the cooldown like any
        # other. The new pod cannot have booted a second later, so the fleet is
        # still below the floor on the next iteration and only the stamp can
        # stop a second pod being asked for.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        now = time.time()

        await make_a_decision(
            autoscaler,
            now,
            current_replicas=FLOOR_REPLICAS - 1,
            total_available=busy_available(),
        )
        await make_a_decision(
            autoscaler,
            now + 1,
            current_replicas=FLOOR_REPLICAS - 1,
            total_available=busy_available(),
        )

        mock_scale.assert_called_once_with(
            namespace="test-namespace",
            deployment_name="test-deployment",
            replicas=FLOOR_REPLICAS,
        )

    async def test_a_floor_scale_up_arms_the_stabilization_window(
        self, autoscaler, mocker, floor_settings, cleanup_autoscaler
    ):
        # The other stamp. Every scale-down guard is elapsed before the
        # scale-up, and the scale-down attempt is on a fleet well above the
        # floor, so the freshly armed anchor is the only thing that can refuse
        # it -- a floor scale-up must not be a pod the fleet can hand straight
        # back.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        now = time.time()
        expire_cooldowns(autoscaler, now)

        await make_a_decision(
            autoscaler,
            now,
            current_replicas=FLOOR_REPLICAS - 1,
            total_available=busy_available(),
        )
        mock_scale.reset_mock()
        await attempt_scale_down(autoscaler, now)

        mock_scale.assert_not_called()

    async def test_a_reporting_fleet_short_of_spec_replicas_does_not_trip_the_floor(
        self, new_autoscaler, floor_settings, freezer, poll_driver
    ):
        # The floor keys on spec.replicas, not on how many pods answered. Here
        # the deployment is AT the floor while only two pods report -- a pod
        # mid-restart, or one whose metrics endpoint is down -- and a floor
        # keyed on reporters would answer that by adding a fourth pod the
        # deployment does not need. Driven through the real iteration so the
        # replica count comes from get_deployment_replicas, as in production.
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer, replicas=FLOOR_REPLICAS)

        await driver.poll(busy_available(), pod_count=FLOOR_REPLICAS - 1)

        driver.scale_deployment.assert_not_called()

    async def test_a_freshly_constructed_instance_enforces_the_floor_at_once(
        self, new_autoscaler, floor_settings, freezer, poll_driver
    ):
        # The floor is evaluated statelessly from the live settings and the
        # current replica count, so a scaler that has just restarted enforces
        # it on its first observed iteration with no state to rebuild -- the
        # same fail-safe amnesia the scale-up cooldown already has.
        #
        # This is also the non-vacuity twin of the test above: same two
        # reporting pods, same availability, only spec.replicas differs.
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer, replicas=FLOOR_REPLICAS - 1)

        await driver.poll(busy_available(), pod_count=FLOOR_REPLICAS - 1)

        driver.scale_deployment.assert_called_once_with(
            namespace="test-namespace",
            deployment_name="test-deployment",
            replicas=FLOOR_REPLICAS,
        )

    async def test_a_no_metrics_iteration_performs_no_floor_scale_up(
        self, new_autoscaler, floor_settings, freezer, poll_driver
    ):
        # Enforcement is limited to iterations that reach a decision. A fleet
        # whose pods have all stopped answering is below the floor as far as
        # the metrics go, but the absence of an observation is not an
        # observation, and the test above shows this same instance and spec
        # DOES scale once an iteration reaches the decision.
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer, replicas=FLOOR_REPLICAS - 1)

        await driver.poll_no_metrics()

        driver.scale_deployment.assert_not_called()

    async def test_a_no_running_pods_iteration_performs_no_floor_scale_up(
        self, new_autoscaler, floor_settings, freezer, poll_driver
    ):
        # The first early return, same contract: nothing was observed, so
        # nothing is decided -- not even the floor, which needs no metrics of
        # its own and would otherwise be tempting to enforce here.
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer, replicas=FLOOR_REPLICAS - 1)

        await driver.poll_no_running_pods()

        driver.scale_deployment.assert_not_called()

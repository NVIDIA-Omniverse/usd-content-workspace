# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The scaling decision for the autoscaler.

This module is part of Autoscaler (notification_common/scaler/autoscaler.py),
which inherits AutoscalerDecisionMixin. It turns one iteration's capacity
reading into a scale-up, a scale-down or no action, applying the replica floor
and ceiling, the cooldowns and the post-scale-up stabilization window. It is a
separate module only to keep autoscaler.py readable whole; it is internal, and
Autoscaler stays the class to import.

Autoscaler.__init__ creates all the state. This mixin reads _k8s_client,
_last_scale_up_time, _last_scale_down_time and _scale_up_stabilization_anchor
from it, and declares them below as annotations only so that those reads are
typed.

The mixin never reads the clock. A timestamp arrives as the now parameter,
which _scaling_iteration reads once per iteration so that the window sample and
every time-based guard agree on when "now" was; autoscaler.py stays the only
one of Autoscaler's modules that calls time.time().

Records from this module log under the literal name
"notification_common.scaler.autoscaler", not under this module's __name__.
Both log formats print the logger name and operators filter the autoscaler's
lines on it, so the code that moved here from autoscaler.py keeps logging under
the name its records always carried.
"""

import logging

from notification_common.scaler.k8s_client import K8sClient
from notification_common.scaler.scaler_settings import scaler_settings

logger = logging.getLogger("notification_common.scaler.autoscaler")


class AutoscalerDecisionMixin:
    """The scaling decision for Autoscaler; see the module docstring."""

    _k8s_client: K8sClient
    _last_scale_up_time: float
    _last_scale_down_time: float
    _scale_up_stabilization_anchor: float

    async def _make_scaling_decision(
        self,
        now: float,
        total_available: int,
        windowed_available: int | None,
        pod_capacity: int,
        max_available: int,
        current_replicas: int,
        starting_pods: int,
    ) -> None:
        """
        Make and execute a scaling decision based on available capacity.

        Scale-up: When the instantaneous available capacity falls below the
        minimum threshold, or when the deployment is below the replica floor.
        Both take the same action, so capacity pressure is tested first and the
        reason logged is the one that actually justifies the scale-up.
        Scale-down: When the windowed minimum available capacity exceeds the
        minimum + one pod's worth of capacity.

        The floor keys on the deployment's spec.replicas -- what
        K8sClient.get_deployment_replicas returns -- not on how many pods are
        reporting metrics. That is what makes it reach the case it exists for: a
        chart that omits spec.replicas so a helm upgrade cannot fight the
        autoscaler leaves Kubernetes defaulting a fresh Deployment to 1, and a
        fleet that never sees load has no capacity pressure to climb from. It is
        evaluated statelessly from the live settings and the current replica
        count, so a scaler that has just restarted enforces the floor on its
        first observed iteration with no anchored state to rebuild -- amnesia on
        the up path is fail-safe, as it already is for the scale-up cooldown.

        Enforcement is limited to iterations that reach a decision at all: the
        two early returns in _scaling_iteration (no running pods, no metrics
        from any pod) still take no action and record no sample, because the
        absence of an observation is not an observation.

        :param now: Timestamp shared with the window sample for this iteration
        :param total_available: Total available slots across all pods, as read
            this iteration
        :param windowed_available: Minimum available slots over the trailing
            scale-down window; None when the window is not yet backed by
            observation, which forbids scale-down
        :param pod_capacity: Largest capacity reported by any healthy
            reporter; 0 means the capacity is unknown and scale-down is
            suppressed
        :param max_available: Max available capacity on any single pod
            (will be deleted first during scale-down)
        :param current_replicas: Current number of replicas
        :param starting_pods: Number of pods still starting up (did
            not respond to the metrics endpoint)
        """
        min_capacity = scaler_settings.scaler_min_available_capacity
        scale_down_threshold = min_capacity + pod_capacity

        # The floor actually enforced. Clamped to the ceiling so a min > max
        # misconfiguration cannot ask for a scale-up that _try_scale_up's max
        # check refuses, which would log "Already at max replicas" at WARNING on
        # every poll for the life of the process. _log_startup_config names that
        # misconfiguration once at startup instead.
        effective_floor = min(
            scaler_settings.scaler_min_replicas, scaler_settings.scaler_max_replicas
        )

        # Deliberately asymmetric: the capacity-pressure scale-UP branch reads
        # the instantaneous capacity, never the windowed minimum. Running out of
        # capacity is an emergency and must not be damped -- waiting a window to
        # confirm it would be waiting while clients are refused. Only the
        # scale-DOWN side demands sustained evidence. (Kubernetes draws the same
        # line: its HPA defaults the scale-up stabilization window to 0 and the
        # scale-down one to 300 seconds.)
        if total_available < min_capacity:
            await self._try_scale_up(
                now,
                current_replicas,
                starting_pods,
                reason=f"available {total_available} < min {min_capacity}",
            )

        # The replica minimum is a floor in both directions, not merely a lower
        # bound on scale-down: a fleet found below it is raised to it whatever
        # the load. Subordinate to capacity pressure above only because the two
        # branches take the same action and the pressing reason is the one worth
        # logging. Sitting above the scale-down chain costs nothing -- a fleet
        # below the floor is one the min-replicas clamp in _try_scale_down would
        # refuse to shrink anyway.
        elif current_replicas < effective_floor:
            await self._try_scale_up(
                now,
                current_replicas,
                starting_pods,
                reason=(
                    f"below min replicas {effective_floor} "
                    f"(available {total_available})"
                ),
            )

        # A pod_capacity of 0 means no reporter published a usable capacity, so
        # the deadband below cannot be evaluated: treat the capacity as unknown
        # and refuse to scale down. This is defense in depth and is not
        # reachable through _scaling_iteration — with every reporter at 0,
        # total_available is -sum(channels_in_use) <= 0, which is always below
        # the (validator-enforced >= 1) min_capacity, and the capacity-pressure
        # branch above tests that same instantaneous value, so such a fleet
        # always scales up instead. Smoothing does not change this: it replaces
        # only the scale-down input. Only a direct call to this method with a
        # hand-built (pod_capacity=0, total_available >= min_capacity) pair and
        # current_replicas >= effective_floor exercises the warning — below the
        # floor, the branch above claims the iteration first.
        elif pod_capacity <= 0:
            logger.warning(
                "Suppressing scale-down: no reporter published a usable pod "
                f"capacity (pod_capacity={pod_capacity}, "
                f"available {total_available} >= min {min_capacity})"
            )

        # Only scale down if we'd still have min_capacity after losing a pod,
        # judged on the windowed minimum so that a momentary trough in load
        # cannot buy a pod deletion. The deadband itself is unchanged, and
        # pod_capacity stays the current snapshot's: what a deletion would cost
        # is a property of the fleet as it is now, not of its history.
        elif (
            windowed_available is not None
            and windowed_available >= scale_down_threshold
        ):
            await self._try_scale_down(
                now,
                current_replicas,
                windowed_available,
                total_available,
                pod_capacity,
                max_available,
                starting_pods,
            )

        # Smoothing changed the outcome: this iteration's reading on its own
        # would have permitted the scale-down and the window refused it. At
        # INFO because the suppression messages inside _try_scale_down are
        # DEBUG and therefore invisible at production log levels, and gated on
        # the outcome actually changing so it costs at most one line per poll,
        # only while the fleet is sitting on the threshold.
        elif total_available >= scale_down_threshold:
            window = scaler_settings.scaler_scale_down_window_seconds
            window_min = "n/a" if windowed_available is None else windowed_available
            logger.info(
                "Suppressing scale-down: excess capacity not sustained "
                f"(available now {total_available}, window min {window_min} "
                f"over {window}s, threshold {scale_down_threshold})"
            )

    async def _try_scale_up(
        self,
        now: float,
        current_replicas: int,
        starting_pods: int,
        *,
        reason: str,
    ) -> None:
        """
        Attempt to scale up the deployment.

        :param now: Current timestamp
        :param current_replicas: Current number of replicas
        :param starting_pods: Number of pods still starting up
        :param reason: Why the scale-up was asked for, rendered verbatim in the
            SCALE UP line. Required rather than defaulted because more than one
            condition reaches here, and the line must not assert a capacity
            shortfall for a scale-up the replica floor asked for.
        """
        # Don't scale up if there are already pods starting.
        # Wait for them to become ready first.
        if starting_pods > 0:
            logger.info(f"Skipping scale-up: {starting_pods} pod(s) " f"still starting")
            return

        # Check cooldown
        time_since_last = now - self._last_scale_up_time
        if time_since_last < scaler_settings.scaler_scale_up_cooldown_seconds:
            logger.info(
                f"In scale-up cooldown "
                f"({time_since_last:.0f}s/"
                f"{scaler_settings.scaler_scale_up_cooldown_seconds}s)"
            )
            return

        # Check max replicas
        if current_replicas >= scaler_settings.scaler_max_replicas:
            logger.warning(
                f"Already at max replicas ({scaler_settings.scaler_max_replicas})"
            )
            return

        # Scale up by 1
        new_replicas = current_replicas + 1
        logger.info(f"SCALE UP: {current_replicas} -> {new_replicas} ({reason})")

        await self._k8s_client.scale_deployment(
            namespace=scaler_settings.scaler_target_namespace,
            deployment_name=scaler_settings.scaler_target_deployment,
            replicas=new_replicas,
        )

        self._last_scale_up_time = now

        # Both stamps happen only here, after scale_deployment actually
        # succeeded. A scale-up that was gated (pods still starting, at max
        # replicas) or cooled down added no capacity, so it must not hold off
        # scale-down.
        self._scale_up_stabilization_anchor = now

    async def _try_scale_down(
        self,
        now: float,
        current_replicas: int,
        windowed_available: int,
        total_available: int,
        pod_capacity: int,
        max_available: int,
        starting_pods: int,
    ) -> None:
        """
        Attempt to scale down the deployment.

        :param now: Current timestamp
        :param current_replicas: Current number of replicas
        :param windowed_available: Minimum available capacity over the trailing
            scale-down window -- the value the decision was made on
        :param total_available: Total available capacity across all pods as
            read this iteration, carried purely so the log line can report the
            fleet's current state alongside the windowed value it acted on
        :param pod_capacity: Largest capacity reported by any healthy
            reporter, which bounds what a single deletion can cost
        :param max_available: Max available capacity on any single pod (will be
            deleted first)
        :param starting_pods: Number of pods still starting up. Scale-down waits
            for the fleet to settle: the moment a starting pod begins reporting,
            total_available jumps by a full pod-step, which can cross the
            scale-down deadband and immediately undo the scale-up that just
            completed.
        """
        min_capacity = scaler_settings.scaler_min_available_capacity

        # Don't scale down while pods are starting, symmetric with the scale-up
        # gate. Checked first so the cooldown timestamp is never consulted or
        # stamped for a decision that was going to be refused anyway.
        #
        # Known limitation: K8sClient._parse_pods only emits PodInfo for pods
        # that already have a podIP, so a pod created seconds ago is invisible
        # here. This closes the large window (pod exists, booting, not yet
        # reporting) but not the brief pre-IP sliver; the scale-down cooldown
        # remains the backstop for that.
        if starting_pods > 0:
            logger.info(f"Skipping scale-down: {starting_pods} pod(s) still starting")
            return

        # Don't scale down for a stabilization period after a scale-up actually
        # executed. Sits directly after the starting-pods gate so the two "the
        # fleet just grew / is growing" refusals stay together, and before the
        # cooldown for the same reason that gate is first: never consult or
        # stamp the cooldown for a decision already refused.
        #
        # At INFO, like the other scale-down suppression lines: this is the "why
        # did it not scale down" answer an incident timeline needs, and it is
        # invisible at production log levels as DEBUG. The volume is bounded --
        # _try_scale_down is only reached once the windowed comparison has
        # already passed. The scaling-decision suppression lines in this
        # function (starting-pods, this stabilization gate, cooldown, and
        # min-replicas) are all INFO so the refusal reason is reconstructable
        # from production logs regardless of which gate wins.
        stabilization = scaler_settings.scaler_post_scale_up_stabilization_seconds
        time_since_scale_up = now - self._scale_up_stabilization_anchor
        if time_since_scale_up < stabilization:
            logger.info(
                f"In post-scale-up stabilization window "
                f"({time_since_scale_up:.0f}s/{stabilization}s)"
            )
            return

        # Check cooldown
        time_since_last = now - self._last_scale_down_time
        if time_since_last < scaler_settings.scaler_scale_down_cooldown_seconds:
            logger.info(
                f"In scale-down cooldown "
                f"({time_since_last:.0f}s/"
                f"{scaler_settings.scaler_scale_down_cooldown_seconds}s)"
            )
            return

        # Check min replicas
        if current_replicas <= scaler_settings.scaler_min_replicas:
            logger.info(
                f"Already at min replicas ({scaler_settings.scaler_min_replicas})"
            )
            return

        # Scale down by 1. The pod with the most available capacity will be
        # deleted first (due to deletion cost annotation).
        new_replicas = current_replicas - 1
        # Both terms come from the same snapshot. Subtracting a single pod's
        # current availability from the windowed minimum would mix a historical
        # quantity with a current one and describe a fleet that never existed.
        remaining_available = total_available - max_available
        logger.info(
            f"SCALE DOWN: {current_replicas} -> {new_replicas} "
            f"(window min {windowed_available} >= min {min_capacity} + "
            f"pod_capacity {pod_capacity}, "
            f"available now {total_available}, "
            f"remaining after scale: ~{remaining_available})"
        )

        await self._k8s_client.scale_deployment(
            namespace=scaler_settings.scaler_target_namespace,
            deployment_name=scaler_settings.scaler_target_deployment,
            replicas=new_replicas,
        )

        self._last_scale_down_time = now

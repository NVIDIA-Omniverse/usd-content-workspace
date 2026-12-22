# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Autoscaler for services with channel pool limits.

This module provides the main autoscaling loop that:
1. Polls pods for channel pool metrics
2. Calculates total available capacity across all pods
3. Makes scaling decisions against a minimum available capacity threshold and
   a minimum replica floor. Scale-up fires on either of two conditions: the
   instantaneous available capacity is below the threshold, or the deployment
   sits below the replica floor. Scale-down is deliberately not symmetric with
   either: it requires sustained excess capacity -- the minimum observed over a
   trailing window -- and is additionally suppressed for a stabilization period
   after any scale-up that actually executed, so the fleet cannot hand back a
   pod it just added
4. Scales the deployment via Kubernetes API
"""

import asyncio
import logging
import signal
import time
from collections import deque

from notification_common.config import logging_config
from notification_common.scaler.k8s_client import K8sClient, K8sClientError, PodInfo
from notification_common.scaler.metrics_client import MetricsClient, ChannelPoolMetrics
from notification_common.scaler.scaler_settings import scaler_settings
from notification_common.scaler.autoscaler_capacity import AutoscalerCapacityMixin
from notification_common.scaler.autoscaler_decision import AutoscalerDecisionMixin

logger = logging.getLogger(__name__)

# Annotation key for pod deletion cost (Kubernetes built-in feature)
_POD_DELETION_COST_ANNOTATION = "controller.kubernetes.io/pod-deletion-cost"


class Autoscaler(AutoscalerCapacityMixin, AutoscalerDecisionMixin):
    """
    Autoscaler for services with channel pool capacity limits.

    Monitors total available capacity across all pods and scales the
    deployment up or down to maintain a minimum available capacity buffer.

    The loop, the lifecycle and the pod deletion-cost annotations live here.
    Capacity accounting comes from AutoscalerCapacityMixin
    (scaler/autoscaler_capacity.py) and the scaling decision from
    AutoscalerDecisionMixin (scaler/autoscaler_decision.py). Every piece of
    state, including what the mixins read, is created in __init__ below.
    """

    def __init__(self):
        self._k8s_client = K8sClient()
        self._metrics_client = MetricsClient()

        # Anchor for every time-based guard that protects capacity. A scaler
        # pod that restarts mid-incident (node drain, rollout, OOM, eviction)
        # has no memory of what the previous instance did, so any such guard
        # that starts at the epoch reads as "long expired" and fires on the
        # very first iteration after the restart. Any state added later that
        # slows scale-down (minimum-over-a-window tracking, post-scale-up
        # stabilization) must initialize from this field for the same reason:
        # a restart must never be a way to bypass it.
        self._process_start_time: float = time.time()

        # Deliberate asymmetry: only the scale-DOWN cooldown is armed from
        # process start. Amnesia on the down path is fail-dangerous (a restart
        # removes capacity during an incident); on the up path it is fail-safe
        # (at worst one extra pod, and the starting_pods gate in _try_scale_up
        # closes the loop as soon as that pod is visible). Anchoring the
        # scale-up cooldown would instead delay emergency scale-up by a full
        # cooldown after every restart, which is exactly the reaction time we
        # need to preserve.
        self._last_scale_up_time: float = 0
        self._last_scale_down_time: float = self._process_start_time

        self._last_available_capacity: int = 0

        # Trailing (timestamp, total_available) samples feeding the scale-down
        # decision, which uses their minimum rather than the latest reading.
        # The window is anchored at _process_start_time, never at the first
        # sample: a scaler that just restarted has no memory of what the
        # previous instance saw, and must observe a full window of sustained
        # excess capacity itself before it may give any capacity back.
        self._capacity_window: deque[tuple[float, int]] = deque()

        # Post-scale-up stabilization: scale-down stays suppressed until this
        # anchor is older than the configured stabilization window. This is a
        # separate field from _last_scale_up_time on purpose. That one stays 0
        # so a restarted scaler can still scale up immediately (and so
        # _get_poll_interval does not read a fresh process as "recently scaled
        # up"); this one is armed from process start so a restart cannot be a
        # way to bypass the window. Post-restart the process-start-anchored
        # scale-down cooldown dominates it anyway, so the window is inert
        # there -- it can only ever be the more conservative of the two.
        self._scale_up_stabilization_anchor: float = self._process_start_time

        self._shutdown_event = asyncio.Event()

    async def run(self) -> None:
        """
        Run the autoscaler main loop.

        This method runs indefinitely, polling pods and making scaling
        decisions until a shutdown signal is received.
        """
        self._log_startup_config()
        self._setup_signal_handlers()

        try:
            await self._main_loop()
        finally:
            await self._cleanup()

    @staticmethod
    def _log_startup_config() -> None:
        """Log the autoscaler configuration on startup."""
        logger.info(
            f"Starting autoscaler for deployment "
            f"'{scaler_settings.scaler_target_deployment}' "
            f"in namespace '{scaler_settings.scaler_target_namespace}'"
        )
        min_cap = scaler_settings.scaler_min_available_capacity
        down_cooldown = scaler_settings.scaler_scale_down_cooldown_seconds
        down_window = scaler_settings.scaler_scale_down_window_seconds
        stabilization = scaler_settings.scaler_post_scale_up_stabilization_seconds
        logger.info(
            f"Config: min_available_capacity={min_cap}, "
            f"min_replicas={scaler_settings.scaler_min_replicas}, "
            f"max_replicas={scaler_settings.scaler_max_replicas}, "
            f"scale_down_cooldown={down_cooldown}s "
            f"(armed_from=process_start), "
            f"scale_down_window={down_window}s, "
            f"post_scale_up_stabilization={stabilization}s"
        )

        # A floor above the ceiling is reported once here rather than rejected
        # by a cross-field validator, for the reason scaler_settings.py records
        # for the window/stabilization pair: a cross-field failure raises at
        # import time and crashes the scaler instead of degrading it. The
        # decision path clamps only the UPWARD enforcement to the ceiling, so
        # the misconfiguration costs no capacity -- but it does mean the two
        # directions stop agreeing on one number, and where the fleet settles
        # depends on which side of the pair it started on. An operator has to
        # be told exactly once, in those terms.
        if scaler_settings.scaler_min_replicas > scaler_settings.scaler_max_replicas:
            logger.warning(
                f"min_replicas ({scaler_settings.scaler_min_replicas}) is above "
                f"max_replicas ({scaler_settings.scaler_max_replicas}); the two "
                f"directions are enforced at different values: upward floor "
                f"enforcement is capped at max_replicas "
                f"({scaler_settings.scaler_max_replicas}), while scale-down "
                f"still refuses to shrink below the configured min_replicas "
                f"({scaler_settings.scaler_min_replicas}), so the fleet holds "
                f"wherever it already sits within "
                f"[{scaler_settings.scaler_max_replicas}, "
                f"{scaler_settings.scaler_min_replicas}]"
            )

    def _setup_signal_handlers(self) -> None:
        """Set up signal handlers for graceful shutdown."""
        loop = asyncio.get_running_loop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            # noinspection PyTypeChecker
            loop.add_signal_handler(sig, self._handle_shutdown_signal)

    def _handle_shutdown_signal(self) -> None:
        """Handle shutdown signals."""
        logger.info("Received shutdown signal, stopping autoscaler...")
        self._shutdown_event.set()

    async def _main_loop(self) -> None:
        """The main autoscaling loop."""
        while not self._shutdown_event.is_set():
            try:
                await self._scaling_iteration()
            except K8sClientError as e:
                logger.error(f"Kubernetes API error: {e}")
            except Exception as e:
                logger.exception(f"Unexpected error in scaling iteration: {e}")

            # Determine the poll interval based on current state
            poll_interval = self._get_poll_interval()

            # Wait for the poll interval, but allow early exit on shutdown
            try:
                await asyncio.wait_for(
                    self._shutdown_event.wait(), timeout=poll_interval
                )
            except asyncio.TimeoutError:
                pass  # Normal timeout, continue the loop

    async def _scaling_iteration(self) -> None:
        """Perform a single scaling iteration."""
        pods = await self._k8s_client.list_pods(
            namespace=scaler_settings.scaler_target_namespace,
            label_selector=scaler_settings.label_selector,
        )

        # Drop terminating pods (deletionTimestamp set) up front, before any
        # capacity accounting. A pod on SIGTERM stays phase=Running with a
        # podIP and keeps answering /metrics/channel-pool with its full
        # channels_total for the whole settle + drain window. It still admits
        # new streams until the drain begins (through any settle delay, while
        # the routing layer converges on its removal), then refuses every new
        # stream, so its reported slots are not capacity the fleet can rely on.
        # Filter here, where pod identity is still in scope, so a terminating pod is
        # never scraped, never in the capacity sum, not counted as a starting
        # pod, and gets no deletion-cost patch. This is orthogonal to readiness:
        # _scaling_iteration deliberately keeps unready Running pods (an unready
        # pod may be saturated and must still be counted).
        live_pods = [p for p in pods if not p.terminating]

        running_pods = [p for p in live_pods if p.phase == "Running"]
        non_running_pods = [p for p in live_pods if p.phase != "Running"]

        if not running_pods:
            logger.warning("No running pods found")
            return

        # Attempt to collect metrics from ALL running pods, not
        # just ready ones. The metrics response itself tells us
        # whether an unready pod is saturated (responded) or
        # still starting up (did not respond).
        metrics = await self._collect_metrics(running_pods)

        if not metrics:
            logger.warning("Could not get metrics from any pod")
            return

        # Pods that returned metrics are either ready or saturated
        # (capacity-exhausted). Pods that are Running but did NOT
        # return metrics are genuinely still starting up. Non-Running
        # pods (e.g. Pending) are also starting.
        pods_with_metrics = {m.pod_name for m in metrics}
        starting_pods = non_running_pods + [
            p for p in running_pods if p.name not in pods_with_metrics
        ]

        await self._update_pod_deletion_costs(running_pods, metrics)

        total_available, pod_capacity, max_available = self._calculate_capacity(metrics)

        current_replicas = await self._k8s_client.get_deployment_replicas(
            namespace=scaler_settings.scaler_target_namespace,
            deployment_name=(scaler_settings.scaler_target_deployment),
        )

        total_capacity = sum(m.channels_total for m in metrics)
        total_used = total_capacity - total_available

        # One timestamp for the whole iteration, shared by the window sample
        # and by every time-based guard the decision consults, so the sample
        # and the cooldowns can never disagree about when "now" was.
        now = time.time()

        # Only iterations that actually produced metrics record a sample. The
        # early returns above (no running pods, no metrics from any pod)
        # deliberately do not: the absence of an observation is not an
        # observation of low load, and recording one would let a metrics
        # outage age into permission to scale down.
        windowed_available = self._record_available_capacity(now, total_available)

        window_min = "n/a" if windowed_available is None else windowed_available
        logger.info(
            f"Pods: {len(metrics)} reporting, "
            f"{len(starting_pods)} starting | "
            f"Capacity: {total_used}/{total_capacity} used, "
            f"{total_available} available "
            f"(min: {scaler_settings.scaler_min_available_capacity}), "
            f"window min {window_min}"
            f" | Replicas: {current_replicas}"
        )

        # Adaptive polling stays on the instantaneous reading. Hot polling is
        # meant to react to a real low reading as it happens, and feeding it
        # the window minimum would only hold polling hot long after the load
        # that justified it went away.
        self._last_available_capacity = total_available

        await self._make_scaling_decision(
            now,
            total_available,
            windowed_available,
            pod_capacity,
            max_available,
            current_replicas,
            len(starting_pods),
        )

    async def _update_pod_deletion_costs(
        self,
        monitored_pods: list[PodInfo],
        metrics: list[ChannelPoolMetrics],
    ) -> None:
        """
        Update pod deletion cost annotations based on available capacity.

        Pods with more available capacity get a lower (more negative) deletion
        cost, making them preferred for deletion during scale-down. Pods with
        less available capacity (more active clients) get a higher deletion
        cost, protecting them from deletion.

        Pods that failed to return metrics are given a high deletion cost to
        protect them from deletion (we can't know their actual utilization).

        :param monitored_pods: All pods being monitored for metrics
        :param metrics: Metrics from pods that responded successfully
        """
        namespace = scaler_settings.scaler_target_namespace

        pods_with_metrics = {m.pod_name for m in metrics}

        # Update deletion costs sequentially. With typically < 10 pods, this
        # adds negligible latency and avoids connection/timeout issues that
        # can occur with concurrent requests to the K8s API.
        for m in metrics:
            # Use negative available capacity as deletion cost.
            # Pods with more available capacity have a lower (more negative)
            # cost and are preferred for deletion. This ensures the pod with
            # the most available capacity is deleted first during scale-down.
            available_capacity = m.channels_total - m.channels_in_use
            deletion_cost = str(-available_capacity)
            await self._patch_pod_deletion_cost(namespace, m.pod_name, deletion_cost)

        # For pods that didn't return metrics, set a high deletion cost to
        # protect them from deletion. We don't know their utilization, so we
        # assume they may have active connections.
        for pod in monitored_pods:
            if pod.name not in pods_with_metrics:
                # Use a high positive value to protect the pod from deletion
                logger.warning(
                    f"Pod {pod.name} did not return metrics, "
                    "setting high deletion cost to protect it"
                )
                await self._patch_pod_deletion_cost(namespace, pod.name, "1000000")

    async def _patch_pod_deletion_cost(
        self, namespace: str, pod_name: str, deletion_cost: str
    ) -> None:
        """
        Patch the deletion cost annotation on a single pod.

        :param namespace: The Kubernetes namespace
        :param pod_name: The name of the pod
        :param deletion_cost: The deletion cost value to set
        """
        try:
            await self._k8s_client.patch_pod_annotation(
                namespace=namespace,
                pod_name=pod_name,
                annotation_key=_POD_DELETION_COST_ANNOTATION,
                annotation_value=deletion_cost,
            )
        except K8sClientError as e:
            logger.warning(f"Failed to update deletion cost for pod {pod_name}: {e}")

    def _get_poll_interval(self) -> float:
        """
        Get the appropriate poll interval based on current capacity.

        Uses adaptive polling: faster when capacity is low, or we recently
        scaled, slower when capacity is high and stable.

        :return: Poll interval in seconds
        """
        now = time.time()
        min_capacity = scaler_settings.scaler_min_available_capacity

        # Use fast polling if:
        # 1. We recently scaled up (still stabilizing)
        # 2. Available capacity is below 2x the minimum (getting tight)
        recent_scale_up = (
            now - self._last_scale_up_time
            < scaler_settings.scaler_scale_up_cooldown_seconds * 2
        )
        capacity_is_low = self._last_available_capacity < min_capacity * 2

        if recent_scale_up or capacity_is_low:
            return scaler_settings.scaler_poll_interval_hot_seconds
        else:
            return scaler_settings.scaler_poll_interval_cold_seconds

    async def _cleanup(self) -> None:
        """Clean up resources."""
        logger.info("Cleaning up autoscaler resources...")
        await self._k8s_client.close()
        await self._metrics_client.close()
        logger.info("Autoscaler shutdown complete")


async def run_autoscaler() -> None:
    """
    Entry point for running the autoscaler.

    This function creates an Autoscaler instance and runs it.
    """
    # Configure logging through the same function as the main service, so the
    # scaler honours OMNI_EVENTS_STRUCTURED_LOGGING too, at its own level.
    # trace_context=False because the scaler never calls
    # configure_observability, so nothing sets trace ids on its records. Its
    # lines must carry no trace fields whatever OMNI_EVENTS_TRACING_ENABLED or
    # OMNI_EVENTS_TELEMETRY_ENABLED say; otherwise a tracing flag inherited
    # from its environment would print [trace_id=0 span_id=0] on every line.
    logging_config.configure_logging(
        level=scaler_settings.scaler_log_level, trace_context=False
    )

    # Validate settings
    if not scaler_settings.scaler_target_deployment:
        raise ValueError("OMNI_EVENTS_SCALER_TARGET_DEPLOYMENT must be set")

    if scaler_settings.scaler_min_available_capacity < 1:
        raise ValueError("OMNI_EVENTS_SCALER_MIN_AVAILABLE_CAPACITY must be at least 1")

    logger.info("Autoscaler starting...")
    autoscaler = Autoscaler()
    await autoscaler.run()

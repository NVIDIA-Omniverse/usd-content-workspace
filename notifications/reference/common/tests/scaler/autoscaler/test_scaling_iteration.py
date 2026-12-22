# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import AsyncMock

import pytest

from notification_common.scaler.k8s_client import PodInfo
from tests.scaler.autoscaler.conftest import (
    FLEET_REPLICAS,
    POLL_STEP_SECONDS,
    idle_available,
    make_metrics,
    make_pod_info,
)


@pytest.mark.asyncio
class TestUpdatePodDeletionCosts:
    async def test_updates_deletion_cost_for_all_pods(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_patch = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "patch_pod_annotation", mock_patch)

        ready_pods = [make_pod_info(1), make_pod_info(2), make_pod_info(3)]
        # Pod 1: 50 in use (50 available), Pod 2: 80 in use (20 available),
        # Pod 3: 30 in use (70 available)
        metrics = [make_metrics(1, 50), make_metrics(2, 80), make_metrics(3, 30)]

        await autoscaler._update_pod_deletion_costs(ready_pods, metrics)

        assert mock_patch.call_count == 3
        # Deletion cost is negative available capacity.
        # Pod-3 has the most available (70), so the lowest cost (-70), deleted first.
        # Pod-2 has the least available (20), so highest cost (-20), protected.
        mock_patch.assert_any_call(
            namespace="test-namespace",
            pod_name="pod-1",
            annotation_key="controller.kubernetes.io/pod-deletion-cost",
            annotation_value="-50",  # 100 - 50 = 50 available, cost = -50
        )
        mock_patch.assert_any_call(
            namespace="test-namespace",
            pod_name="pod-2",
            annotation_key="controller.kubernetes.io/pod-deletion-cost",
            annotation_value="-20",  # 100 - 80 = 20 available, cost = -20
        )
        mock_patch.assert_any_call(
            namespace="test-namespace",
            pod_name="pod-3",
            annotation_key="controller.kubernetes.io/pod-deletion-cost",
            annotation_value="-70",  # 100 - 30 = 70 available, cost = -70
        )

    async def test_continues_on_patch_failure(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        from notification_common.scaler.k8s_client import K8sClientError

        # First call fails, second succeeds
        mock_patch = AsyncMock(side_effect=[K8sClientError("Failed"), None])
        mocker.patch.object(autoscaler._k8s_client, "patch_pod_annotation", mock_patch)

        ready_pods = [make_pod_info(1), make_pod_info(2)]
        metrics = [make_metrics(1, 50), make_metrics(2, 80)]

        # Should not raise, continues to next pod
        await autoscaler._update_pod_deletion_costs(ready_pods, metrics)

        # Both pods should have been attempted
        assert mock_patch.call_count == 2

    async def test_empty_metrics_and_pods_does_nothing(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_patch = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "patch_pod_annotation", mock_patch)

        await autoscaler._update_pod_deletion_costs([], [])

        mock_patch.assert_not_called()

    async def test_sets_high_deletion_cost_for_pods_without_metrics(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_patch = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "patch_pod_annotation", mock_patch)

        # 3 ready pods, but only 2 returned metrics (pod-3 didn't respond)
        ready_pods = [make_pod_info(1), make_pod_info(2), make_pod_info(3)]
        metrics = [make_metrics(1, 50), make_metrics(2, 80)]

        await autoscaler._update_pod_deletion_costs(ready_pods, metrics)

        # 3 calls: 2 for pods with metrics + 1 for the pod without metrics
        assert mock_patch.call_count == 3

        # Pod without metrics gets high deletion cost to protect it
        mock_patch.assert_any_call(
            namespace="test-namespace",
            pod_name="pod-3",
            annotation_key="controller.kubernetes.io/pod-deletion-cost",
            annotation_value="1000000",
        )
        # Pods with metrics get normal deletion costs
        mock_patch.assert_any_call(
            namespace="test-namespace",
            pod_name="pod-1",
            annotation_key="controller.kubernetes.io/pod-deletion-cost",
            annotation_value="-50",
        )
        mock_patch.assert_any_call(
            namespace="test-namespace",
            pod_name="pod-2",
            annotation_key="controller.kubernetes.io/pod-deletion-cost",
            annotation_value="-20",
        )

    async def test_all_pods_missing_metrics_get_high_deletion_cost(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_patch = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "patch_pod_annotation", mock_patch)

        # 2 ready pods, but neither returned metrics
        ready_pods = [make_pod_info(1), make_pod_info(2)]
        metrics = []  # No metrics returned

        await autoscaler._update_pod_deletion_costs(ready_pods, metrics)

        # Both pods should get high deletion cost
        assert mock_patch.call_count == 2
        mock_patch.assert_any_call(
            namespace="test-namespace",
            pod_name="pod-1",
            annotation_key="controller.kubernetes.io/pod-deletion-cost",
            annotation_value="1000000",
        )
        mock_patch.assert_any_call(
            namespace="test-namespace",
            pod_name="pod-2",
            annotation_key="controller.kubernetes.io/pod-deletion-cost",
            annotation_value="1000000",
        )


@pytest.mark.asyncio
class TestScalingIteration:
    async def test_counts_only_non_reporting_pods_as_starting(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # The starting-pods gate is only as good as this derivation: a pod that
        # DID report is settled even when it reports zero capacity, while a
        # Pending pod and a Running pod that stayed silent are both starting.
        pending_pod = make_pod_info(1, ready=False, phase="Pending")
        silent_pod = make_pod_info(2, ready=False)
        zero_capacity_pod = make_pod_info(3)
        healthy_pod = make_pod_info(4)
        mocker.patch.object(
            autoscaler._k8s_client,
            "list_pods",
            AsyncMock(
                return_value=[
                    pending_pod,
                    silent_pod,
                    zero_capacity_pod,
                    healthy_pod,
                ]
            ),
        )
        mocker.patch.object(
            autoscaler,
            "_collect_metrics",
            AsyncMock(return_value=[make_metrics(3, 0, 0), make_metrics(4, 50)]),
        )
        mocker.patch.object(autoscaler, "_update_pod_deletion_costs", AsyncMock())
        mocker.patch.object(
            autoscaler._k8s_client, "get_deployment_replicas", AsyncMock(return_value=4)
        )
        mock_decision = AsyncMock()
        mocker.patch.object(autoscaler, "_make_scaling_decision", mock_decision)

        await autoscaler._scaling_iteration()

        # Forwarded positionally as (now, total_available, windowed_available,
        # pod_capacity, max_available, current_replicas, starting_pods).
        assert mock_decision.call_args.args[6] == 2


@pytest.mark.asyncio
class TestScalingIterationExcludesTerminatingPods:
    """
    Pins that a terminating pod (metadata.deletionTimestamp set,
    ``PodInfo.terminating=True``) is dropped from the fleet view up front in
    ``_scaling_iteration``.

    A pod on SIGTERM stays phase=Running with a podIP and keeps answering
    /metrics/channel-pool with its full ``channels_total`` for the whole
    settle + drain window. It still admits new streams until the drain begins
    (through any settle delay, while the routing layer converges on its
    removal), then refuses every new stream, so its reported slots are not
    capacity the fleet can rely on. If they were summed into
    ``total_available``, a rolling-update / scale-down-under-load rollout would
    read plenty of free capacity and refuse to scale up while real clients are
    being turned away.

    Each test wires a fleet of one healthy Running pod near capacity (10 free)
    and one terminating Running pod reporting ~720 phantom-free. ``_collect_metrics``
    is stubbed with a side effect keyed on the pods it is actually handed, so a
    dropped filter is observable: the terminating pod would be scraped and its
    720 slots would surface. This is deliberately orthogonal to readiness --
    ``TestScalingIterationCountsUnreadyRunningPod`` pins that an unready (but not
    terminating) Running pod is still counted.
    """

    @staticmethod
    def _healthy_pod() -> PodInfo:
        # Running, ready, NOT terminating. 90/100 in use -> 10 available.
        return PodInfo("pod-1", "10.0.0.1", ready=True, phase="Running")

    @staticmethod
    def _terminating_pod() -> PodInfo:
        # Running with a podIP, but deletionTimestamp set -> terminating.
        return PodInfo(
            "pod-2", "10.0.0.2", ready=True, phase="Running", terminating=True
        )

    @staticmethod
    def _metrics_by_name() -> dict:
        # pod-2 reports 720 phantom-available; only the filter keeps it out.
        return {
            "pod-1": make_metrics(1, 90, 100),
            "pod-2": make_metrics(2, 0, 720),
        }

    def _stub_fleet(self, autoscaler, mocker, replicas: int = FLEET_REPLICAS):
        """Wire list_pods + a pod-keyed _collect_metrics; return the collect mock."""
        metrics_by_name = self._metrics_by_name()

        def fake_collect(pods):
            return [metrics_by_name[p.name] for p in pods if p.name in metrics_by_name]

        collect = AsyncMock(side_effect=fake_collect)
        mocker.patch.object(
            autoscaler._k8s_client,
            "list_pods",
            AsyncMock(return_value=[self._healthy_pod(), self._terminating_pod()]),
        )
        mocker.patch.object(autoscaler, "_collect_metrics", collect)
        mocker.patch.object(
            autoscaler._k8s_client,
            "get_deployment_replicas",
            AsyncMock(return_value=replicas),
        )
        return collect

    async def test_terminating_pod_not_counted_in_total_available(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        self._stub_fleet(autoscaler, mocker)
        mocker.patch.object(autoscaler, "_update_pod_deletion_costs", AsyncMock())
        mock_decision = AsyncMock()
        mocker.patch.object(autoscaler, "_make_scaling_decision", mock_decision)

        await autoscaler._scaling_iteration()

        # Only the healthy pod's 10 free slots count -- NOT 10 + 720. Forwarded
        # positionally as (now, total_available, ...).
        assert mock_decision.call_args.args[1] == 10

    async def test_terminating_pod_is_not_scraped_for_metrics(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        collect = self._stub_fleet(autoscaler, mocker)
        mocker.patch.object(autoscaler, "_update_pod_deletion_costs", AsyncMock())
        mocker.patch.object(autoscaler, "_make_scaling_decision", AsyncMock())

        await autoscaler._scaling_iteration()

        scraped = {p.name for p in collect.call_args.args[0]}
        assert scraped == {"pod-1"}

    async def test_terminating_pod_gets_no_deletion_cost_patch(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        self._stub_fleet(autoscaler, mocker)
        # Let the REAL _update_pod_deletion_costs run; stub only the K8s patch.
        patch_annotation = AsyncMock()
        mocker.patch.object(
            autoscaler._k8s_client, "patch_pod_annotation", patch_annotation
        )
        mocker.patch.object(autoscaler, "_make_scaling_decision", AsyncMock())

        await autoscaler._scaling_iteration()

        patched = {c.kwargs["pod_name"] for c in patch_annotation.call_args_list}
        assert patched == {"pod-1"}

    async def test_terminating_pod_lets_scale_up_fire(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        self._stub_fleet(autoscaler, mocker)
        mocker.patch.object(autoscaler, "_update_pod_deletion_costs", AsyncMock())
        scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", scale)

        # Real _make_scaling_decision: with the phantom 720 excluded,
        # total_available is 10 < min 30, so the scale-up branch fires. If the
        # terminating pod were counted (730 available) it would not.
        await autoscaler._scaling_iteration()

        scale.assert_called_once()
        assert scale.call_args.kwargs["replicas"] == FLEET_REPLICAS + 1


@pytest.mark.asyncio
class TestScalingIterationCountsUnreadyRunningPod:
    """
    Orthogonality guard: the terminating-pod filter is NOT a readiness filter.

    An unready (readinessProbe failing) but NOT terminating Running pod may be
    saturated -- it can be holding every one of its channels while reporting
    NOT_READY -- so it must stay in the capacity sum. Dropping unready pods
    would erase real load and manufacture phantom headroom, the exact mirror of
    the bug the terminating filter fixes.
    """

    async def test_unready_running_pod_still_counts(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # Unready, Running, NOT terminating; reports 90/100 -> 10 available.
        unready = PodInfo("pod-1", "10.0.0.1", ready=False, phase="Running")
        mocker.patch.object(
            autoscaler._k8s_client, "list_pods", AsyncMock(return_value=[unready])
        )
        mocker.patch.object(
            autoscaler,
            "_collect_metrics",
            AsyncMock(return_value=[make_metrics(1, 90)]),
        )
        mocker.patch.object(autoscaler, "_update_pod_deletion_costs", AsyncMock())
        mocker.patch.object(
            autoscaler._k8s_client,
            "get_deployment_replicas",
            AsyncMock(return_value=FLEET_REPLICAS),
        )
        mock_decision = AsyncMock()
        mocker.patch.object(autoscaler, "_make_scaling_decision", mock_decision)

        await autoscaler._scaling_iteration()

        # Counted (total_available == 10) and NOT treated as a starting pod.
        assert mock_decision.call_args.args[1] == 10
        assert mock_decision.call_args.args[6] == 0


@pytest.mark.asyncio
class TestScalingIterationEarlyReturnRecordsNoSample:
    """
    Pins that an early-returning iteration joins NO sample to the window.

    ``_scaling_iteration`` has two early returns -- no running pods, and no
    metrics from any running pod -- and the ``_record_available_capacity``
    call sits AFTER both, on purpose: the source comment beside it states that
    the absence of an observation is not an observation of low load, and that
    recording one would let a metrics outage age into permission to scale
    down. That is an anti-flapping safety property (it guards against the
    replica whipsaw of the 2026-08-11 incident), yet nothing pinned it: a
    refactor that moved the recording call above the early returns would record
    ``total_available`` from ``_calculate_capacity([])`` -- which is 0 -- and no
    test would fail.

    Each test warms the window with real idle polls past the no-amnesia
    horizon, so a recorded blackout sample would be OBSERVABLE in the
    forwarded minimum rather than hidden behind the None-returning warm-up
    guard, then interposes two blackout iterations and checks the forwarded
    ``windowed_available`` (positional arg 2 of ``_make_scaling_decision``) is
    unperturbed. The blackout gap is kept shorter than the window so a real
    idle sample still straddles the cutoff -- the blackout iterations are the
    only thing that could move the minimum.

    Honest asymmetry: the plausible regression is concentrated on the "no
    metrics" return, where a hoisted record would insert 0. A refactor moving
    the record above the "no running pods" return cannot even compute
    ``total_available`` there, so that test pins the early return's contract
    for completeness rather than guarding an equally-likely bug.
    """

    async def test_a_no_metrics_iteration_joins_no_sample_to_the_window(
        self,
        new_autoscaler,
        mocker,
        mock_settings,
        short_scale_down_window,
        freezer,
        poll_driver,
    ):
        # The load-bearing case: a hoisted record would insert
        # _calculate_capacity([]) == 0 twice inside the warmed window, dropping
        # the forwarded min() from idle_available() to 0.
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer)
        window = short_scale_down_window
        mock_decision = AsyncMock()
        mocker.patch.object(autoscaler, "_make_scaling_decision", mock_decision)

        # Warm the window past the no-amnesia horizon so the forwarded minimum
        # is backed by observation -- not a vacuous None that would mask a
        # blackout insert.
        await driver.poll_for(idle_available(), duration=window + POLL_STEP_SECONDS)
        assert mock_decision.call_args.args[2] == idle_available()

        # Two blackout iterations, their combined gap kept shorter than the
        # window so a real idle sample still straddles the cutoff after them.
        await driver.poll_no_metrics()
        driver.advance(POLL_STEP_SECONDS)
        await driver.poll_no_metrics()

        driver.advance(POLL_STEP_SECONDS)
        await driver.poll(idle_available())

        # Identical to the pre-blackout baseline: the blackout iterations
        # recorded nothing, so the minimum never dropped toward 0.
        assert mock_decision.call_args.args[2] == idle_available()

    async def test_a_no_running_pods_iteration_joins_no_sample_to_the_window(
        self,
        new_autoscaler,
        mocker,
        mock_settings,
        short_scale_down_window,
        freezer,
        poll_driver,
    ):
        # Completeness: pins the first early return's contract. A record
        # hoisted above it has no metrics to derive total_available from, so
        # this guards the contract rather than an equally-likely regression.
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer)
        window = short_scale_down_window
        mock_decision = AsyncMock()
        mocker.patch.object(autoscaler, "_make_scaling_decision", mock_decision)

        await driver.poll_for(idle_available(), duration=window + POLL_STEP_SECONDS)
        assert mock_decision.call_args.args[2] == idle_available()

        await driver.poll_no_running_pods()
        driver.advance(POLL_STEP_SECONDS)
        await driver.poll_no_running_pods()

        driver.advance(POLL_STEP_SECONDS)
        await driver.poll(idle_available())

        assert mock_decision.call_args.args[2] == idle_available()

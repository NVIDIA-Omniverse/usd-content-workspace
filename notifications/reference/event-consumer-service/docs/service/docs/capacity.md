<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(ecs-capacity)=
# Capacity

Each pod carries a limited number of non-durable streams. Two terms matter:

- **Pinned**: a gRPC stream from a client connected straight to a pod through the chart's main Kubernetes Service. The proxy can't move it to another pod.
- **Re-routable**: any REST/SSE stream, or a gRPC stream that came through the chart's proxy (`HTTPProxy`). The proxy can send it to another pod.

(ecs-capacity-per-pod-thresholds)=
## Per-pod thresholds

At the chart defaults, a pod passes three thresholds as its non-durable stream count grows:

| Streams on the pod | What happens | Setting that moves it | Watch |
|---|---|---|---|
| Above 720 | The pod reports not ready. Existing streams continue, and new direct clients go to other pods. Proxied clients can still reach it. | `rabbitmq.channel_pool_size` (100) × `rabbitmq.channel_client_limit` (8), minus `rabbitmq.readiness_min_available_channels` (80) | `channel_pool.total_client_count` with `pool="non_durable"` |
| 2,071 | New re-routable streams are refused. The proxy retries them on another pod. | `rabbitmq.max_re_routable_streams_per_pod` (default: halfway between 800 and the cap) | `channel_pool.admission.shed_total` with `reason="shed_threshold"` |
| 3,342 (the cap) | Every new non-durable stream is refused. | `rabbitmq.broker_stream_memory_budget_mib` (1024) divided by `channelPoolAutoscaling.maxReplicas` (10), and `rabbitmq.channel_prefetch_count` (15); or a fixed `rabbitmq.max_non_durable_streams_per_pod` | `channel_pool.admission.shed_total` with `reason="memory_cap"`, and the WARNING log `Capacity check: memory-safe stream cap reached` |

A refused client gets HTTP `503` or gRPC `RESOURCE_EXHAUSTED` and should retry with backoff. {ref}`Monitoring <ecs-monitoring>` lists the metrics.

The cap protects broker memory, and its budget covers the whole fleet, so adding pods does not raise it. When pods refuse at the cap under real load, raise the broker's RAM and `rabbitmq.broker_stream_memory_budget_mib` together, or lower `rabbitmq.channel_prefetch_count`. {ref}`Broker <ecs-broker>` covers broker memory.

Keep the cap above the pod's 800-stream target. With the other defaults, that means `maxReplicas` at 41 or less and `channel_prefetch_count` at 71 or less. Beyond either, pods refuse every new stream before reaching the load they are sized for.

**Direct clients must not send the `X-Via-Proxy` header.** The chart's proxy adds it to mark proxied gRPC streams. A direct client that sends it is refused at 2,071 instead of the cap.

**Single replica.** With one pod there is nowhere to re-route, so set `rabbitmq.max_re_routable_streams_per_pod` to the cap. With autoscaling off, `replicaCount` replaces `maxReplicas` as the divisor, so one pod gets the whole budget. Check that the budget matches your broker's memory.

(ecs-capacity-durable-operations)=
## Durable operations

Durable streams, durable-queue create, update and delete, and dead-letter management use a separate pool. Non-durable load never blocks them. Each pod serves up to 100 at once (`rabbitmq.durable_channel_pool_size`).

When that pool is full, durable operations get `503` or `RESOURCE_EXHAUSTED`, and the pod logs `Capacity check: durable pool exhausted`. Watch `channel_pool.total_client_count` with `pool="durable"`. If it reaches the limit, raise `rabbitmq.durable_channel_pool_size`.

(ecs-capacity-autoscaler)=
## Autoscaler

The chart's own autoscaler is on by default. It reads each pod's spare stream capacity over REST, so keep `service.rest.enabled: true`. Don't add a HorizontalPodAutoscaler for the same Deployment.

| Setting | Default | Adjust when |
|---|---|---|
| `channelPoolAutoscaling.minReplicas` | `3` | You need more always-on headroom. Lowering it can make the fleet scale up and down repeatedly under bursty clients. Must be at least 1. |
| `channelPoolAutoscaling.maxReplicas` | `10` | Your target stream count needs more pods (see below). Changing it restarts every service pod. |
| `channelPoolAutoscaling.minAvailableCapacity` | `800` | Spare streams the fleet keeps, about one pod. Raise it if single clients open bursts larger than one pod. |

The autoscaler adds a pod as soon as spare capacity falls below `minAvailableCapacity`. It removes one only after spare capacity stays well above it for 5 minutes, and at most once every 30 minutes.

To stop the service, scale the Deployment to 0 by hand; the autoscaler leaves it there. To start it again, run `kubectl scale deployment/event-consumer-service -n storage-apis --replicas=<minReplicas>`.

(ecs-capacity-fleet-sizing)=
## Fleet sizing

Each pod adds 720 streams to the autoscaler's view of capacity.
Size `maxReplicas × 720` to cover your peak streams plus `channelPoolAutoscaling.minAvailableCapacity` (800), so the autoscaler keeps its spare pod at peak. For example, for 12,000 streams set `channelPoolAutoscaling.maxReplicas: 18` (18 × 720 = 12,960). The per-pod cap then becomes 1,857 at the default budget, still above 800. Alternatively, keep 10 pods and set `rabbitmq.channel_client_limit: 16`, which gives each pod 1,520 streams.

Then size the broker for the same stream count ({ref}`Broker <ecs-broker>`).

(ecs-capacity-proxy-settings)=
## Proxy settings

These apply when the chart's Contour `HTTPProxy` is on (`httpProxy.enabled`). They need Contour 1.14 or later.

| Setting | Default | Adjust when |
|---|---|---|
| `httpProxy.streaming.loadBalancerPolicy.strategy` | `RoundRobin` | Set `WeightedLeastRequest` only when most consumers come through the proxy. With many direct clients, it piles new streams onto the busiest pod. |
| `httpProxy.streaming.retryPolicy.enabled` | `true` | Retries a new stream on another pod when a pod refuses it for capacity or the stream never reached a pod. |
| `httpProxy.streaming.retryPolicy.count` | `2` | Extra attempts per stream. More add load when the whole fleet is full. |
| `httpProxy.unary.retryPolicy.enabled` | `true` | Retries create, update and delete calls only when the request never reached a pod, so a retry never repeats an operation. |
| `httpProxy.unary.retryPolicy.count` | `3` | Extra attempts per call. All attempts share `httpProxy.timeoutPolicy.response` (10 s). |

To turn a retry policy off, set `enabled: false`; `count: 0` does not turn it off. When every pod is full, the client still gets `503` or `RESOURCE_EXHAUSTED`.

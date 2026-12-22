<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(eas-scaling)=
# Scaling

The service keeps no state between requests, so any pod can serve any request and you can add or remove pods at any time.
Each publish takes a few milliseconds of broker time.

(eas-scaling-replicas)=
## Replicas and autoscaling

The chart runs one pod by default.
Run at least two in production so a pod restart or rollout does not stop publishing.

To scale on CPU use, turn on the autoscaler:

```yaml
autoscaling:
  enabled: true
  minReplicas: 2
  maxReplicas: 10
  targetCPUUtilizationPercentage: 70
```

While autoscaling is on, `replicaCount` is ignored.
Set `maxReplicas` to what your broker can take: every pod adds broker connections and channels.

(eas-scaling-resources)=
## CPU and memory

The chart's defaults are requests of `250m` CPU and `256Mi` memory, and limits of `500m` and `512Mi`.
Start there and adjust from measured use under your peak load.

Memory grows with request size and concurrency.
Allow more if you raise `rest.maxRequestBytes`, or if you turn on access records, which hold an extra copy of each REST request body until it finishes ({ref}`Access records <eas-access-logs-cost>`).

(eas-scaling-channels)=
## Broker channels

Each pod opens up to `rabbitmq.channel_pool_size` broker channels (chart default 25) for publishing.
When more publishes are in progress than that, they share the open channels instead of waiting, so the pool is not a limit on concurrent publishes.
Sharing has one cost: if the broker closes a shared channel, every publish on it fails.

If you would rather have a hard limit, set `rabbitmq.channel_overflow_enabled: false`.
Publishes beyond the pool then wait up to `rabbitmq.channel_wait_ms` (500) and fail if no channel frees up.
The failure reaches the client as a failed result ({ref}`Monitoring <eas-monitoring-what-to-watch>`).

Each pod's channels count against the broker's channel limit per connection and its total resources, so size the broker for `channel_pool_size` × the maximum pod count.

(eas-scaling-limits)=
## Request limits

These limits protect the service and are the same on every pod:

| Limit | Value | Configurable |
|---|---|---|
| REST request body | 4 MiB | Yes, `rest.maxRequestBytes` |
| gRPC request message | 4 MiB | No |
| Events per batch | 1 to 1000 | No |
| One event's message, as JSON | 64 KiB | No |

A request over a limit is refused whole and publishes nothing.
What clients see is in the {api-guide}`API guide <publishing-events.html#when-a-request-breaks-a-limit>`.
There is no rate limit; scale out to take more load.

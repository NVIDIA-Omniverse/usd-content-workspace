<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(ecs-index)=
# Event Consumer Service

The Event Consumer Service is the receiving side of Omniverse notifications.
The Event Aggregation Service publishes events to a RabbitMQ broker, and this service delivers them to subscribed clients over gRPC and an optional REST API with server-sent event (SSE) streams.

```text
publishers ──► Event Aggregation Service ──► RabbitMQ "events" exchange ──► Event Consumer Service ──► clients
```

This guide is for operators who install, configure, run, upgrade and monitor the service in their own Kubernetes cluster with its Helm chart.
Client developers should read the {api-guide}`Notifications API guide <index.html>`.

(ecs-index-queues)=
## Durable and non-durable queues

Each subscription is a RabbitMQ queue bound to the `events` exchange with the client's filters.

- **Non-durable:** lives for one stream, plus 20 seconds afterwards so a reconnecting client misses nothing.
- **Durable:** created by a client with an ID and kept across disconnects, collecting events while no one reads. The broker deletes it after 24 hours without a reader. Messages that expire or cannot be delivered go to a dead-letter queue that operators can inspect and replay.

(ecs-index-ports)=
## What it serves

| Port | Protocol | Use |
|---|---|---|
| `50051` | gRPC | The consumer API, health checks and reflection |
| `8000` | HTTP | The REST API with SSE streams, the health check `/api/v1beta/health` and the OpenAPI pages |

The chart also runs an autoscaler pod that adds and removes service pods as streams come and go.

(ecs-index-dependencies)=
## External systems

| System | Required | Used for |
|---|---|---|
| RabbitMQ, with its management API | Yes | Queues and queue policies |
| Identity provider | With authentication | Checking bearer tokens |
| Permission service | With `permissions.enabled` | Durable-queue and event permissions |
| Storage API | With `permissions.storage_permissions.enabled` | Storage-event permissions on non-durable streams |
| Redis or Valkey | No (`redis.enabled`) | Caching storage permissions across reconnects |
| Contour | For clients outside the cluster | The chart's `HTTPProxy` ingress |
| OpenTelemetry collector | No | Traces and metrics |

The Event Aggregation Service has its own {eas-guide}`operator guide <index.html>`.

(ecs-index-documentation)=
## Documentation

- {ref}`Deployment <ecs-deployment>`: install, check, expose and uninstall.
- {ref}`Authentication and permissions <ecs-authentication>`: who may call, and what they may read.
- {ref}`Configuration <ecs-configuration>`: chart settings and their defaults.
- {ref}`Broker <ecs-broker>`: RabbitMQ requirements, credentials and sizing.
- {ref}`Dead-letter queue <ecs-dead-letter-queue>`: inspect and replay undelivered messages.
- {ref}`Capacity <ecs-capacity>`: stream limits, autoscaling and fleet sizing.
- {ref}`Monitoring <ecs-monitoring>`: health, logs, metrics and traces.
- {ref}`Access records <ecs-access-logs>`: a record of each API call, and choosing which calls to record.
- {ref}`Operations <ecs-operations>`: upgrades, changes and shutdown.
- {ref}`Troubleshooting <ecs-troubleshooting>`: symptoms, causes and fixes.

```{toctree}
:maxdepth: 1
:caption: Contents:
deployment
authentication
configuration
broker
dead-letter-queue
capacity
monitoring
access-logs
operations
troubleshooting
```

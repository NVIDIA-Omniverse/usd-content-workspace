<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(eas-index)=
# Event Aggregation Service

The Event Aggregation Service is the publishing side of Omniverse notifications.
Other services, such as the Storage Service, send it events, and it publishes them to a RabbitMQ broker.
The Event Consumer Service reads them from the same broker and delivers them to subscribed clients.

```text
publishers ──► Event Aggregation Service ──► RabbitMQ "events" exchange ──► Event Consumer Service ──► clients
```

This guide is for operators who install, configure, run, upgrade and monitor the service in their own Kubernetes cluster with its Helm chart.
Client developers who call the publish API should read the {api-guide}`Notifications API guide <index.html>`.

(eas-index-what-it-serves)=
## What it serves

| Port | Protocol | Use |
|---|---|---|
| `50051` | gRPC | The publish API, gRPC health checks and gRPC server reflection |
| `8000` | HTTP | The REST publish API (`POST /api/v1beta/events` and `/events/batch`), the health check `GET /api/v1beta/health`, and the OpenAPI pages `/docs` and `/redoc` |

The service stores nothing itself.
Events that reach the broker wait in the Event Consumer Service's queues until a client reads them.

(eas-index-external-systems)=
## External systems

- **RabbitMQ** (required): the broker it publishes to. See {ref}`Broker <eas-broker>`.
- **An identity provider or token validator** (optional): checks callers' bearer tokens. See {ref}`Authentication <eas-authentication>`.
- **The permission service** (optional): decides which callers may publish which event types.
- **An OpenTelemetry collector** (optional): receives traces and metrics. See {ref}`Monitoring <eas-monitoring>`.

The Event Consumer Service has its own {ecs-guide}`operator guide <index.html>`.

```{toctree}
:maxdepth: 1
:caption: Contents:
deployment
authentication
configuration
broker
scaling
monitoring
access-logs
operations
troubleshooting
```

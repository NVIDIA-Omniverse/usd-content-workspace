# Event Consumer Service — component map

> **Applies to:** Event Consumer Service · **Released:** 1.11.0 chart and image (usd-content-workspace Developer Guide 1.3.0 / NGC inventory) · **This repo's snapshot:** [v0.2 source table](versions-source-snapshot.md) · **Sources:** [`notifications/reference/event-consumer-service/`](../../../notifications/reference/event-consumer-service/), the [source skill package](../NOTICE.md) upstream `event-consumer-service` skill

This page is a table of contents. Read the linked file before answering, and confirm the deployed version ([capture a deployment](versions-capture-a-deployment.md)) before applying configuration.

## What it is

The consume side of the notification path. Clients open non-durable streams (ephemeral queues with a 20-second reconnect grace) or durable streams (RabbitMQ quorum queues that buffer across disconnects), over gRPC (`EventConsumerService`) or REST with Server-Sent Events. It authorizes each delivered event, manages durable queues, and gives operators a gRPC dead-letter triage stream. It requires RabbitMQ 4.x, and the chart applies a broker policy through the management API.

| Fact | Value (snapshot) |
|---|---|
| gRPC port | Chart `service.grpc.port: 50051`. Standalone process default `OMNI_EVENTS_GRPC_PORT=[::]:50052` (README, docs, and conformance examples use 50052). |
| REST port | `8000` (`service.rest.port`). REST is on in the chart (`service.rest.enabled: true`) and off for a standalone process (`OMNI_EVENTS_REST_API_ENABLED=False`). |
| Health | gRPC health (liveness service `liveness`; readiness reflects stream capacity and drain); REST `GET /api/v1beta/health` and `/api/v1/health`, unauthenticated |
| Capacity metrics | `GET /api/v1beta/metrics/channel-pool` (and `/api/v1/...`), unauthenticated, per pod, scraped by the chart's channel-pool autoscaler |
| Telemetry | OTLP/gRPC (`observability.*` or legacy `telemetry.*`) |
| Discovery | `ListServices` (`v2alpha`) unauthenticated on the gRPC port, type `notification-consumer`, REST entry `notifications-consumer` at `/api/v1beta`. Opt in with `service.annotations`. With `httpProxy.enabled`, the chart adds `discovery.omniverse.nvidia.com/external-rest-endpoint` and `external-grpc-endpoint` annotations, because the HTTPProxy routes through a separate `-envoy` Service. |
| Auth (snapshot chart) | The chart defaults to `principalSource: jwtUnverified`, which decodes tokens without validating them. Set `principalSource: jwt` explicitly for signature, audience and expiry checks. Configure the OpenID URI and accepted audience. The former unverified-JWT opt-in has been removed. |
| REST CORS | `service.rest.corsAllowOrigins` (default `[]`, no CORS from the service; `*` and `null` fail the render). Separate from the ingress `httpProxy.corsPolicy` |
| Secret | `envSecretName` (default `event-consumer-env`): key `rabbitmq_uri`; key `redis_uri` only when `redis.enabled` |
| Policy hook | Post-install/post-upgrade Job applying RabbitMQ policy `event-queue-limits` (pattern `^event-queue:`, apply-to `quorum_queues`); needs a management-API Secret |
| Autoscaling | Own channel-pool autoscaler Deployment (`channelPoolAutoscaling.*`, 3–10 replicas by default), not an HPA |

## Route by task

| Task | Source |
| --- | --- |
| Build the source pinned to notification-common 8.3.1 | [BUILDING.md](../../../notifications/reference/event-consumer-service/BUILDING.md), [package manifest](../../../notifications/reference/event-consumer-service/pyproject.toml), [image helper](deploy-building-from-source.md#event-aggregation-and-event-consumer) |
| Install | [Deployment](../../../notifications/reference/event-consumer-service/docs/service/docs/deployment.md), [chart values](../../../notifications/reference/event-consumer-service/helm/event-consumer-service/values.yaml), [workspace order](deploy-notifications.md) |
| Configure | [Configuration](../../../notifications/reference/event-consumer-service/docs/service/docs/configuration.md), [authentication](../../../notifications/reference/event-consumer-service/docs/service/docs/authentication.md), [access logs](../../../notifications/reference/event-consumer-service/docs/service/docs/access-logs.md) |
| Call and test | [OpenAPI](../../../notifications/reference/event-consumer-service/openapi.yaml), [wire contracts](apis-notifications.md), [conformance](../../../notifications/reference/event-consumer-service/conformance_tests/README.md) |
| Operate and upgrade | [Operations](../../../notifications/reference/event-consumer-service/docs/service/docs/operations.md), [troubleshooting](../../../notifications/reference/event-consumer-service/docs/service/docs/troubleshooting.md), [changes](../../../notifications/reference/event-consumer-service/CHANGELOG.md) |

For durable queue updates check [management access](../../../notifications/reference/event-consumer-service/docs/service/docs/broker.md) and [dead-letter handling](../../../notifications/reference/event-consumer-service/docs/service/docs/dead-letter-queue.md). Configure [capacity](../../../notifications/reference/event-consumer-service/docs/service/docs/capacity.md) and review [RabbitMQ upgrade order](../../../notifications/reference/event-consumer-service/docs/service/docs/operations.md).

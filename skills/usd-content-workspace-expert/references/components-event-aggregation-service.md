# Event Aggregation Service — component map

> **Applies to:** Event Aggregation Service (publisher) · **Released:** 1.6.0 chart and image (usd-content-workspace Developer Guide 1.3.0 / NGC inventory) · **This repo's snapshot:** [v0.2 source table](versions-source-snapshot.md) · **Sources:** [`notifications/reference/event-aggregation-service/`](../../../notifications/reference/event-aggregation-service/), the [source skill package](../NOTICE.md) upstream `event-aggregation-service` skill

This page is a table of contents. Read the linked file before answering a configuration question, and confirm the version the deployment actually runs ([capture a deployment](versions-capture-a-deployment.md)) before applying a value.

## What it is

The publish side of the Omniverse notification path. Callers send events over gRPC (`EventPublishingService`) or REST (`/api/v1beta`); the service authenticates the caller, optionally checks the `publish-event` permission per event type, and publishes the event to the RabbitMQ topic exchange `events`, where the [Event Consumer Service](components-event-consumer-service.md) delivers it to subscribers. The Storage Service is the main built-in publisher (`omni.storage.*` events).

| Fact | Value (snapshot; read the chart before relying on it) |
|---|---|
| gRPC port | `50051` (`service.port`; `OMNI_EVENTS_GRPC_PORT` default `[::]:50051`) |
| REST port | `8000` (`rest.port`, `OMNI_EVENTS_REST_PORT`); `uv run start` defaults it to `8001` |
| Health | gRPC health (probes use services `liveness` and default); REST `GET /api/v1beta/health` |
| Metrics | OTLP/gRPC export only (`observability.*` or legacy `telemetry.*`); no scrape endpoint |
| Discovery | Answers `CapabilitiesService.ListServices` (`nvidia.omniverse.discovery.capabilities.v2alpha`) unauthenticated on the gRPC port, type `notification-aggregation`, REST entry `notifications-publisher` `v1beta` at `/api/v1beta`. Opt in with `service.annotations: {discovery.omniverse.nvidia.com/enabled: "true"}`. The Service port is named `grpc`, which the operator requires. |
| Auth (snapshot chart) | The chart defaults to `principalSource: jwtUnverified`, which decodes tokens without validating them. Set `principalSource: jwt` explicitly for signature, audience and expiry checks. Configure the OpenID URI and accepted audience. The former unverified-JWT opt-in has been removed. |
| REST CORS | `rest.corsAllowOrigins` (default `[]`, no CORS from the service; `*` and `null` fail the render). Separate from the ingress `httpProxy.corsPolicy` |
| Secret | `envSecretName` (default `event-aggregation-env`), key `rabbitmq_uri` |
| Ingress | Contour `HTTPProxy`: REST at `<host>.<domain>`, gRPC (h2c) at `grpc.<host>.<domain>`; default host `event-aggregation` |

## Route by task

| Task | Source |
| --- | --- |
| Build the source pinned to notification-common 8.3.1 | [BUILDING.md](../../../notifications/reference/event-aggregation-service/BUILDING.md), [package manifest](../../../notifications/reference/event-aggregation-service/pyproject.toml), [image helper](deploy-building-from-source.md#event-aggregation-and-event-consumer) |
| Install | [Deployment](../../../notifications/reference/event-aggregation-service/docs/service/docs/deployment.md), [chart values](../../../notifications/reference/event-aggregation-service/helm/event-aggregation-service/values.yaml), [workspace order](deploy-notifications.md) |
| Configure | [Configuration](../../../notifications/reference/event-aggregation-service/docs/service/docs/configuration.md), [authentication](../../../notifications/reference/event-aggregation-service/docs/service/docs/authentication.md), [access logs](../../../notifications/reference/event-aggregation-service/docs/service/docs/access-logs.md) |
| Call and test | [OpenAPI](../../../notifications/reference/event-aggregation-service/openapi.yaml), [wire contracts](apis-notifications.md), [conformance](../../../notifications/reference/event-aggregation-service/conformance_tests/README.md) |
| Operate and upgrade | [Operations](../../../notifications/reference/event-aggregation-service/docs/service/docs/operations.md), [troubleshooting](../../../notifications/reference/event-aggregation-service/docs/service/docs/troubleshooting.md), [changes](../../../notifications/reference/event-aggregation-service/CHANGELOG.md) |

For publisher sizing use [scaling](../../../notifications/reference/event-aggregation-service/docs/service/docs/scaling.md). Check [request validation](../../../notifications/reference/event-aggregation-service/app/rest/models/event_models.py) before retrying a rejected event.

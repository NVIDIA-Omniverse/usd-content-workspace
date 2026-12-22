<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Notifications API

Connect an event system to clients that react to content changes. The checked-out [Notifications `v1beta` contracts](../../notifications/api/README.md) separate event publishing from consumption, so you can replace either side. The reference services pass events through a message broker, [RabbitMQ](https://www.rabbitmq.com/); a compatible implementation can use a different broker.

| Term | Meaning on this page |
| --- | --- |
| Publisher | Service that implements `EventPublishingService` and sends events to the message broker. The reference publisher is the Event Aggregation Service. |
| Consumer | Service that implements `EventConsumerService` and delivers matching events to subscribed clients. The reference consumer is the Event Consumer Service. |
| Message broker | System that carries events from the publisher to the consumer's queues; RabbitMQ in the reference services. |
| Durable queue | Consumer queue created with `CreateDurableQueue`. It keeps receiving matching events while the client is disconnected, until it is deleted or has no attached consumer for the broker's idle window (24 hours by default). |
| Settlement | The client's acknowledgment (ack) or negative acknowledgment (nack) of a delivered durable-queue message. An unacknowledged or nacked message is redelivered. |
| Management API | RabbitMQ's management HTTP API. The reference consumer can use it to read a durable queue's current filters when updating them; the switch is off by default. |

## Before You Begin

- Choose publishing, consumption, or both.
- Run your implementation against a disposable event namespace and dedicated test identities. The consumer conformance suite creates and deletes durable queues.
- Start a message broker for the service under test. The reference services require RabbitMQ.
- Install [uv](https://docs.astral.sh/uv/), the Python package and project manager, and Python `3.14`. The consumer conformance suite requires Python `>=3.14`; the publisher suite requires `>=3.11`.
- Start at the repository root.
- For authenticated services, have your secret-management workflow inject `CONFORMANCE_AUTH_TOKEN` into the process environment. Do not put the token in the command line or a committed file.

## Implement the Boundary You Need

The [publisher Protobuf](../../notifications/api/protos/nvidia/omniverse/notifications/publisher/v1beta/event_publisher.proto) and [publisher OpenAPI](../../notifications/reference/event-aggregation-service/openapi.yaml) define `PublishEvent` and `BatchPublishEvents`. The [consumer Protobuf](../../notifications/api/protos/nvidia/omniverse/notifications/consumer/v1beta/event_consumer.proto) and [consumer OpenAPI](../../notifications/reference/event-consumer-service/openapi.yaml) define subscriptions, durable queues, and settlement.

The publisher's `Event` message has these fields; the publisher Protobuf is the authority for every limit:

| Field | Type | Required | Constraint and meaning |
| --- | --- | --- | --- |
| `event_type` | String | Yes | 1 to 256 characters matching `^[a-zA-Z0-9._-]+$`, for example `storage.file.created`. |
| `message` | JSON object (`google.protobuf.Struct`) | Yes | Event content; must not be empty; at most 65536 bytes as serialized JSON. |
| `occurred_at` | Timestamp | Yes | When the event occurred; an unset value is refused. |
| `resource.resource_id` | String | For `omni.storage.created`, `omni.storage.deleted`, `omni.storage.dir_created` and `omni.storage.dir_deleted` | Slash-separated key, at most 2048 characters, that consumers filter on, for example `/a/b/c/astronaut.usd`. |

A gRPC request that breaks one of these limits fails with `INVALID_ARGUMENT` and nothing is published. `BatchPublishEvents` accepts 1 to 1000 events. Each `PublishingResult` reports `success` and, on failure, `failure_reason`; the RPC itself completes with `OK` even when publishing failed.

Use the complete schemas for the consumer's request fields and limits. These operations have different observable outcomes:

| Operation | Contract Result | Required Follow-Up |
| --- | --- | --- |
| Publish one event | The request's result records acceptance or failure. | Verify delivery separately through a matching subscription. |
| Subscribe without a durable queue | Stream opens with the documented framing/reconnect data. | Publish after subscribing; check matching and unrelated resource filters. |
| Consume a durable queue | Delivery and settlement follow the queue contract. | Disconnect/reconnect and test redelivery before relying on durability. |
| Batch publish | Result count and errors follow the batch contract. | Check each result, not just the HTTP status. |

Use this exercise to implement a service in your own project:

**Prompt**

```text
Read both Notifications v1beta contracts and choose the publisher, consumer,
or both. Create the implementation outside the imported component directories.
Use a disposable event namespace. Preserve event types, resource addresses,
timestamps, filters, and the documented response/error shapes.

Build the implementation and run the matching public conformance suite.
Then subscribe to a test prefix before publishing a known event. Verify its
delivery and verify that an unrelated prefix does not receive it. For durable
queues, disconnect, publish, reconnect, and test acknowledgment/redelivery.

Test invalid arguments, unknown queue IDs, rejected credentials, and denied
queue operations separately. Report which transport, contract cases, and
end-to-end delivery checks passed. Do not equate an open stream with delivery.
```

Success means the suite passes and the selected end-to-end delivery scenario observes the expected event. The consumer conformance suite alone cannot verify that an acknowledged published message is not redelivered; that requires a publisher and a message broker.

## Configure the Test Runner

Set endpoints to your actual service or to loopback port forwards. The endpoint ports are inputs, not the same across the publisher, consumer, and Kubernetes charts.

| Variable | Type | Required | Value and Meaning |
| --- | --- | --- | --- |
| `CONFORMANCE_REST_ENDPOINT` | URL string | Yes for this guide | Service REST base URL. |
| `CONFORMANCE_GRPC_ENDPOINT` | Host:port string | Yes for this guide | Service gRPC address, without an HTTP URL prefix. |
| `CONFORMANCE_AUTH_TOKEN` | Secret string | For authenticated target | Injected by your credential workflow; never echoed. |
| `CONFORMANCE_AUTH_REQUIRED` | Boolean text | For authenticated target | `true` includes anonymous-request rejection cases; default `false`. |
| `CONFORMANCE_REST_MAX_REQUEST_BYTES` | Positive integer text | Publisher with nondefault limit | Match the configured service limit; default `4194304`. |
| `CONFORMANCE_MANAGEMENT_API_ENABLED` | Boolean text | Consumer | Match whether the service uses the RabbitMQ management API; default `false`. The reference consumer turns it on with `OMNI_EVENTS_RABBITMQ_MANAGEMENT_ENABLED`. |

The [publisher configuration](../../notifications/reference/event-aggregation-service/conformance_tests/README.md#configuration) and [consumer configuration](../../notifications/reference/event-consumer-service/conformance_tests/README.md#configuration) define optional timeouts and health overrides. For queue authorization, the consumer test identity needs the documented create/consume/delete grants covering its newly generated queue IDs.

## Run Publisher Conformance

Before running, start the publisher and its message broker, set its endpoints, and configure authentication as described in [Configure the Test Runner](#configure-the-test-runner).

1. From the repository root, install the locked test dependencies. Expect uv to exit with status zero.

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     cd notifications/reference/event-aggregation-service/conformance_tests
     uv sync --locked --python 3.14
   )
   ```

2. From the repository root, run the suite. It first prints `Waiting for Event Aggregation Service at`, then `Service is ready` when the health endpoint answers.

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     : "${CONFORMANCE_REST_ENDPOINT:?Set the publisher REST base URL}"
     : "${CONFORMANCE_GRPC_ENDPOINT:?Set the publisher gRPC host:port}"
     cd notifications/reference/event-aggregation-service/conformance_tests
     uv run --no-sync run-conformance-tests --wait-for-service
   )
   ```

Expect a pytest summary with no failures and exit code zero. For request-size cases, target the service directly through a private route or loopback port forward; an ingress proxy's independent body limit can mask the service's behavior.

## Run Consumer Conformance

Before running, start the consumer and its message broker, update both endpoints to the consumer, and set `CONFORMANCE_MANAGEMENT_API_ENABLED` to match its management API mode.

1. From the repository root, install the locked test dependencies. Expect uv to exit with status zero.

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     cd notifications/reference/event-consumer-service/conformance_tests
     uv sync --locked --python 3.14
   )
   ```

2. From the repository root, run the suite. It first prints `Waiting for Event Consumer Service at`, then `Service is ready` when the health endpoint answers.

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     : "${CONFORMANCE_REST_ENDPOINT:?Set the consumer REST base URL}"
     : "${CONFORMANCE_GRPC_ENDPOINT:?Set the consumer gRPC host:port}"
     cd notifications/reference/event-consumer-service/conformance_tests
     uv run --no-sync run-conformance-tests --wait-for-service
   )
   ```

Expect a pytest summary with no failures and exit code zero. Record skipped checks rather than treating them as passes. Then test actual publication/delivery using the [notification deployment workflow](full/notifications.md). Anonymous-request rejection cases do not establish token signature, expiry, audience, or policy correctness.

## Recover From a Failure

| Exact Error or Failure | Recovery |
| --- | --- |
| `ERROR: Service at <health endpoint> did not become ready after 60 attempts.` | The suite polled the health endpoint every 3 seconds without a response below HTTP `400`. Check that the service is running, `CONFORMANCE_REST_ENDPOINT` points at it, and any `CONFORMANCE_HEALTH_ENDPOINT` override is correct. |
| `INVALID_ARGUMENT` or HTTP `422` | Compare the failing field and payload with the matching publisher/consumer schema. |
| `NOT_FOUND` or HTTP `404` for a queue | Verify its lifecycle and test endpoint. An unexpected denial can instead indicate insufficient queue grants. |
| `PERMISSION_DENIED` or HTTP `403` | Check queue grants for server-assigned test IDs; do not replace an expected not-found response with an authorization bypass. |
| HTTP `413` during publisher boundary tests | Match `CONFORMANCE_REST_MAX_REQUEST_BYTES` and ensure an intervening proxy is not imposing a smaller limit. |
| `RESOURCE_EXHAUSTED` from a gRPC publish | The request exceeds the server's gRPC inbound message size, 4 MiB by default. Send fewer or smaller events per request. |
| `UpdateDurableQueue` cases fail, for example `test_update_with_empty_new_filter_groups_returns_422` or `test_update_without_current_filter_groups_returns_422`. | The suite ran the cases for the other management API mode. Match `CONFORMANCE_MANAGEMENT_API_ENABLED` to the target's behavior. |
| The subscription stream opens, but no event arrives after a matching publish; no error is returned. | Verify publication, resource filters, queue bindings, and permissions using [notification operations](../../skills/usd-content-workspace-expert/references/operate-notifications.md). |

[Advertise the implemented APIs through Discovery](discovery.md) only after their operations work. Keep publisher and consumer validation results separate when one side still uses the reference service.

<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Notification Services

**Event Aggregation** publishes changes to RabbitMQ. **Event Consumer** streams matching changes to subscribers. Connect the services to your storage backend’s change feed and verify delivery to a subscriber.

| Term | Meaning on This Page |
| --- | --- |
| AMQP | Protocol the services use to talk to RabbitMQ; `rabbitmq_uri` has the form `amqp://<user>:<password>@<host>:<port>/<vhost>`. |
| Vhost | RabbitMQ virtual host: an isolated namespace of queues and permissions. This example uses `workspace`. |
| Quorum queue | Replicated, durable RabbitMQ queue type used for durable event queues. |
| Management API | RabbitMQ HTTP administration API. The consumer's policy hook (a Helm post-install Job) uses it to apply broker policies. |
| `policymaker` tag | RabbitMQ user tag that allows creating policies; required for the policy hook account. |
| `event-queue-limits` | Default name of the broker policy the hook applies to event queues (`policyHook.policy.name`). |
| SQS | Amazon Simple Queue Service: the queue that receives S3 bucket change events for Storage. |
| `VALUES` | Private values directory from [Requirements](requirements.md#prepare-the-values-directory). |
| Contour, ExtensionService | Ingress controller and its auth-extension resource; see [Authentication](authentication.md). |

## Prepare the broker

Start after [Storage](storage.md). If you do not need events or automatic previews, skip to [Discovery](discovery.md). Install Event Aggregation and Event Consumer privately first. Wait for authentication and permissions before enabling the consumer route or connecting Storage to the change feed.

Use the test kubeconfig, namespace `storage-apis`, private `VALUES` directory and published images. Provision persistent RabbitMQ 4.x (4.1.5 or later for the consumer's queue policies) with quorum queues, a dedicated vhost and management API access. Review the [broker prerequisites](../../../skills/usd-content-workspace-expert/references/deploy-notifications.md#rabbitmq). Give each runtime account configure, write and read access on this vhost.

Success: the management UI, or `rabbitmqctl list_permissions -p <vhost>` where you can run it, lists the aggregation and consumer accounts with configure, write and read patterns, and `rabbitmqctl list_users` shows `policymaker` on the policy account. If an account is missing, create it or grant it on this vhost before installing; the services otherwise fail with `ACCESS_REFUSED`.

Obtain the issuer metadata URL and registered API audience from your identity administrator. Use the same values when you [configure the auth extension](authentication.md#configure-the-validator). Create Secrets through your secret manager. Edit [aggregation.yaml](values/aggregation.yaml) and [consumer.yaml](values/consumer.yaml) in `$VALUES`.

| Field | Type | Required here | Value and purpose |
| --- | --- | --- | --- |
| `envSecretName` | String | Yes | `event-aggregation-env` or `event-consumer-env`. Each Secret contains `rabbitmq_uri` for the same vhost with its own credentials. |
| `principalSource` | String | Yes (chart default `jwtUnverified`) | `jwt` validates tokens using the OpenID metadata URL, API audience and `oid` claim. The default `jwtUnverified` reads the caller from the token without verifying it; use it only when every path to the pods passes through the auth extension. The old `allowUnverifiedJwt` key was removed and is ignored; delete it from older overlays. |
| `openId.openIdConfigurationUri` | String URL | Yes for `jwt` | Tenant OpenID Connect metadata URL. |
| `openId.principalIdClaim` | String | Yes | `oid`. |
| `openId.clientRegistrations` | Array of objects | Yes for `jwt` | One entry with `name: default` and `clientId` set to the API app ID; it supplies the accepted audience. |
| `permissions.enabled` | Boolean | Yes | `true`. |
| `permissions.endpoint` | URL string | Yes | Internal Permission Service. Keep both policy checks and consumer Storage checks enabled. |
| `permissions.storage_permissions.enabled`, `.endpoints` | Boolean, array of URL strings | Consumer | `true` and `["http://storage-service:8012"]`; events are delivered only for files the subscriber can read in Storage. |
| `policyHook.managementApi` | Object | Consumer | Set `baseUrl`, `vhost` and `existingSecret.name`. Secret `event-consumer-rabbitmq-mgmt` contains `username` and `password` for a policymaker. |
| `httpProxy.fqdn` | Object | External consumer | Replace `host` and `domain`. Reserve both REST and gRPC hostnames. Enable the route only after the auth extension is ready. |

## Install the services

Before you begin this section, the broker accounts and Secrets from [Prepare the broker](#prepare-the-broker) must exist.

From the repository root, install Event Aggregation first.

```bash
# Run in a Bash terminal.
helm upgrade --install event-aggregation-service \
  notifications/reference/event-aggregation-service/helm/event-aggregation-service \
  -n storage-apis -f "$VALUES/aggregation.yaml" -f "$VALUES/images/aggregation.yaml" --wait
```

Expect `STATUS: deployed`. If pods log `ACCESS_REFUSED`, check the AMQP URI and vhost permissions. Install the consumer after Event Aggregation is ready. Override the route for this first install and leave JWT validation and permission checks enabled.

```bash
# Run in a Bash terminal.
helm upgrade --install event-consumer-service \
  notifications/reference/event-consumer-service/helm/event-consumer-service \
  -n storage-apis -f "$VALUES/consumer.yaml" -f "$VALUES/images/consumer.yaml" \
  --set httpProxy.enabled=false --wait
```

Expect `STATUS: deployed`. Verify `event-queue-limits` on the intended vhost in the management UI. If the policy hook Job fails, the Helm release fails too; the Job log names the request, for example `PUT <url> returned HTTP 401: <reason>`. Check the management URL, `policymaker` tag and vhost before retrying. See [broker operations](../../../skills/usd-content-workspace-expert/references/operate-notifications.md).

Continue to [Discovery](discovery.md). Return here after the [protected routes and identity checks](ingress.md#verify-two-identities) pass.

## Activate the consumer

Before you begin this section, the `auth-extension` ExtensionService must be ready, the [two-identity checks](ingress.md#verify-two-identities) must pass, and the consumer hostname and TLS Secret in `consumer.yaml` must match your environment. The certificate must cover both `events.` and `grpc.events.` names under your domain.

1. Reapply the consumer with the protected route enabled:

   ```bash
   # Run in a Bash terminal.
   helm upgrade event-consumer-service \
     notifications/reference/event-consumer-service/helm/event-consumer-service \
     -n storage-apis -f "$VALUES/consumer.yaml" -f "$VALUES/images/consumer.yaml" --wait
   ```

   Success: `STATUS: deployed`.

2. Check the routes:

   ```bash
   # Run in a Bash terminal.
   kubectl -n storage-apis get httpproxy
   ```

   Success: proxies for `events.example.com` and `grpc.events.example.com` (under your domain) show STATUS `valid`. If a proxy is `invalid`, its status description names the problem; check the TLS Secret name and the `extensionRef` in `consumer.yaml`.

## Connect Storage

Before you begin this section, the consumer must be active ([Activate the consumer](#activate-the-consumer)) and the [authentication and permission checks](ingress.md#verify-two-identities) must pass.

Edit the private copy of [storage-events.yaml](values/storage-events.yaml). Choose a feed for the actual backend. Review the [event formats and queue credentials](../../../storage/reference/storage-service/docs/helm/storage-backend-events.rst).

- **S3**. Send creation and deletion events to a dedicated SQS queue. Grant receive and delete access. Set the queue URL and region. For the sample queue credentials, supply `SQS_ACCESS_ID` and `SQS_SECRET_KEY` in `storage-backend`. The bucket's credentials do not configure the queue.
- **Azure Blob**. Route `Microsoft.Storage.BlobCreated` and `Microsoft.Storage.BlobDeleted` as CloudEvents v1.0 to a dedicated Service Bus queue. Replace `config.storageEvents.projects.sqs` with `config.storageEvents.projects.azureServiceBus`. Set `queueNamespace`, `queueName` and `credentials`. For workload identity, use the reference's `credentials.federated` fields and verify receiver access to this queue. Omit the SQS keys.

Keep `config.notificationClient.enabled: true`. Set the publisher's tenant, application ID and API scope. Store `CLIENT_SECRET` in `storage-publisher`. Grant its service principal `event-aggregation-service:publish-event` on `omni.storage.created` and `omni.storage.deleted`. With [synthetic directory events](../../../storage/reference/storage-service/helm/values.yaml) enabled by default, include `omni.storage.dir_created` and `omni.storage.dir_deleted`. Configure these grants using [notification permissions](../../../skills/usd-content-workspace-expert/references/develop-custom-notifications-adapter-permissions.md). Broker credentials cannot authorize API calls.

| Field in `storage-events.yaml` | Type | Required | Meaning |
| --- | --- | --- | --- |
| `serviceIdentity.clientCredentials.enabled` | Boolean | Yes | `true`; Storage obtains its own token to publish events. |
| `serviceIdentity.clientCredentials.openIdConfigurationUri` | String URL | Yes | Tenant OpenID Connect metadata URL. |
| `serviceIdentity.clientCredentials.clientId` | String | Yes | Storage event-publishing app's application (client) ID. |
| `serviceIdentity.clientCredentials.clientScope` | String | Yes | `<api-app-id>/.default`. |
| `serviceIdentity.clientCredentials.clientSecretRef.name`, `.key` | Strings | Yes | `storage-publisher` and `CLIENT_SECRET`. |
| `config.storageEvents.<id>.sqs.queueUrl` | String | Yes for S3 | SQS queue URL. `<id>` (here `projects`) names the subscriber in diagnostics. |
| `config.storageEvents.<id>.sqs.region` | String | Yes for S3 | AWS region of the queue. |
| `config.storageEvents.<id>.sqs.credentials` | Object | Yes for S3 | Here `accessKey.accessKeyId: ${SQS_ACCESS_ID}` and `accessKey.secretAccessKey: ${SQS_SECRET_KEY}`, read from `storage-backend`. |
| `config.storageEvents.<id>.azureServiceBus.queueNamespace`, `.queueName`, `.credentials` | String, String, Object | Yes for Azure Blob | Service Bus namespace, queue and credentials; replace the `sqs` block. For workload identity, use the reference's `credentials.federated` fields. |
| `config.notificationClient.enabled` | Boolean | Yes | `true`. |
| `config.notificationClient.endpointUrl` | String URL | Yes | `http://event-aggregation-service:50051`. |

Reapply Storage with both its policy and event overlays.

```bash
# Run in a Bash terminal.
helm upgrade --install storage-service storage/reference/storage-service/helm \
  -n storage-apis -f "$VALUES/storage.yaml" -f "$VALUES/storage-auth.yaml" \
  -f "$VALUES/storage-events.yaml" -f "$VALUES/images/storage.yaml" --wait
```

Expect `STATUS: deployed` and a ready deployment. Repeat the [anonymous catalog and identity checks](ingress.md#check-sign-in-bootstrap-and-enforcement) after this upgrade. If the upgrade fails or the checks regress, roll back with `helm rollback storage-service -n storage-apis`, then compare the merged values with [Storage](storage.md#configure-the-backend).

## Verify delivery

Set `EVENTS_URL` to the external HTTPS consumer base URL. Use the writer's private curl `AUTH_CONFIG` from [Ingress Access](ingress.md#prepare-private-client-credentials). Set `PREFIX` to the exact test prefix URL ending in `/`. In a new terminal, subscribe before writing.

The `filter_groups` query parameter is a JSON array:

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `event_type` | String | Yes | Event type to receive, here `omni.storage.created`. |
| `filters[].filter_type` | String | Yes | `eq`, `starts_with_lazy` (shallow prefix), or `starts_with_greedy` (deep prefix). |
| `filters[].resource_id` | String | Yes | Address or prefix to match. |

```bash
# Run in a Bash terminal.
filters=$(jq -cn --arg root "${PREFIX:?Set the test folder URL}" \
  '[{event_type:"omni.storage.created",filters:[{filter_type:"starts_with_greedy",resource_id:$root}]}]')
curl -q --config "${AUTH_CONFIG:?Set the private curl file}" -fsSN -G \
  "${EVENTS_URL:?Set the consumer URL}/api/v1beta/events/stream" \
  --data-urlencode "filter_groups=$filters"
```

The stream sends server-sent event frames: `event: connected` (with `data` holding `reconnect_token`), `event: event` (with `data` holding `event_type`, `principal_identity`, `occurred_at`, `published_at` and `message`), and `event: error` (with `data` holding `message` and `status_code`, after which the stream closes). The [Event Consumer API reference](../../../notifications/reference/event-consumer-service/docs/api-reference.md) defines them.

Wait for `event: connected`. Run the [writer and reader test](integration-tests.md#compare-two-identities) in another terminal. Require `event: event` for the newly created address. Stop the subscription with Ctrl+C. If `event: connected` arrives but no `event: event` follows, trace the message through SQS or Service Bus, Storage, Aggregation and RabbitMQ. Verify the subscriber can list the folder. Retry with a new object after correcting the first broken step.

After delivery passes, continue to [Storage Navigator](navigator.md) or [Thumbnails](thumbnails.md).

## Optional developer checks

Run these tests in the local build shell with disposable data.

### Test the images locally

Before you begin, [build the notification images](build.md#build-the-rest-of-the-workspace). Use a disposable checkout, Bash, Docker Compose 2.24.4 or later and jq. Keep `IMAGE_PREFIX` and `TAG` from the build. Do not supply real tokens. The [test helper](test-events.sh) builds each conformance client, disables host port publishing, isolates the Compose network and removes its test volumes on exit.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/test-events.sh event-aggregation-service
CONFORMANCE_MANAGEMENT_API_ENABLED=false bash docs/getting_started/full/test-events.sh event-consumer-service
CONFORMANCE_MANAGEMENT_API_ENABLED=true bash docs/getting_started/full/test-events.sh event-consumer-service
```

Require each command to exit zero. Inspect `conformance_tests/reports/conformance-results.xml` under each service after each run. Save each report before the next run overwrites it. The consumer runs cover different queue update behavior with RabbitMQ management disabled and enabled. Each skips the cases for the opposite setting. For `AUTH_REQUIRED not set`, record missing coverage and use the [authenticated test instructions](../notifications.md) against a dedicated deployment. If Compose rejects `!reset`, check its version.

For a combined test before connecting a cloud change feed, use the kind lab to [verify delivery and filtering](lab.md#verify-delivery-and-filtering).

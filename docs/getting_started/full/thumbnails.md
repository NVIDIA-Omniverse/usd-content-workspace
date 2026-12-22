<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Thumbnail Service

The **Thumbnail Service** schedules conversions. The **thumbnail task worker** reads each source image, writes a preview and records the association in Metadata. Use a PNG or JPEG for this test. A USD (Universal Scene Description) stage by itself does not exercise the image converter.

[USD Search](usd-search.md#thumbnails) renders its own views. Search 1.5.1 cannot read previews through this service’s association API.

## Before you begin

Complete [Notification Services](notifications.md) through a delivered change event. Verify [Metadata](../metadata.md) on the same backend. Build and publish [both thumbnail images](build.md#build-the-rest-of-the-workspace) at the same revision. Use your private test cluster, `storage-apis` namespace and `VALUES` directory.

Create a dedicated service identity: an application registration that the Thumbnail Service and the thumbnail task worker share. Set the client application ID, tenant and API scope in [thumbnails.yaml](values/thumbnails.yaml). Store `CLIENT_SECRET` in `thumbnails-client`. Use its principal object ID for policies.

| Setting | Type | Required | Meaning |
| --- | --- | --- | --- |
| `serviceIdentity.clientCredentials.enabled` | Boolean | Yes | `true` selects the client credentials flow. Exactly one service identity mode must be enabled. |
| `serviceIdentity.clientCredentials.clientId` | String | Yes | Application (client) ID of the service identity. |
| `serviceIdentity.clientCredentials.clientScope` | String | Yes | Scope requested from the provider, for example `<api-id>/.default`. |
| `serviceIdentity.clientCredentials.openIdConfigurationUri` | URL string | Yes | OpenID Connect metadata URL of the tenant. |
| `serviceIdentity.clientCredentials.clientSecretRef.name` | String | Yes | Existing Secret, `thumbnails-client`. The chart never creates it. |
| `serviceIdentity.clientCredentials.clientSecretRef.key` | String | No, default `CLIENT_SECRET` | Key in that Secret that holds the client secret. |

| Term | Meaning |
| --- | --- |
| `EventType::"omni.thumbnail.generate"` | Cedar policy resource for one event type. Cedar is the policy language of the [Permission Service](permissions.md). |
| `EventResourceId` | Event Consumer Service resource type for fine-grained event checks. Its ID is the event's `resource_id`. |
| RabbitMQ | Message broker behind the [Notification Services](notifications.md). Event Aggregation publishes changes to it; Event Consumer reads them for subscribers. |
| Durable queue | A named RabbitMQ queue that the Event Consumer Service creates for a subscriber, such as the worker's `thumbnail-service-worker-` queue. |

## Grant access

Before you begin, you need the service identity's object ID and policy administrator access to the [Permission Service](permissions.md).

Every grant names the service identity's object ID as principal.

| Grant | Resource | Purpose |
| --- | --- | --- |
| Source reads | Watched folder | The worker reads each source image. |
| Metadata updates | Watched folder | Associations are stored as Storage metadata on the source. |
| Preview reads, writes and deletion | Separate destination prefix | The worker writes previews outside the watched folder. |
| Metadata updates | Destination prefix | Associations are also stored as Storage metadata on the preview. |
| `event-aggregation-service:publish-event` | `EventType::"omni.thumbnail.generate"` | The Thumbnail Service publishes one generate event per preview. |
| `event-consumer-service:create-durable-queues` | Not scoped in this guide | Without it, `CreateDurableQueue` returns `PermissionDenied`. |
| `event-consumer-service:consume-durable-queues` | Not scoped in this guide | The worker and the Thumbnail Service read their durable queues. |
| `event-consumer-service:consume-all-storage-create-events` | Not scoped in this guide | The Thumbnail Service's storage event queue receives `omni.storage.created`. Grant to this trusted service identity only. |
| `event-consumer-service:consume-all-storage-delete-events` | Not scoped in this guide | The same queue receives `omni.storage.deleted`. Grant to this trusted service identity only. |
| `event-consumer-service:generate-thumbnail` | Intended `EventResourceId` resources | Fine-grained check on each generate event. Add it in step 5. |

1. Add one policy for each row of the grant table except the last.

   Result: the policy administrator lists a policy for each of those rows, with the service identity as principal.

2. In `$VALUES/consumer.yaml`, set `permissions.content` to an `event_permissions` entry that maps `omni.thumbnail.generate` to an action such as `generate-thumbnail`:

   ```yaml
   # $VALUES/consumer.yaml: add content under the existing permissions block
   permissions:
     content: |-
       event_permissions:
         - event_type: omni.thumbnail.generate
           action: generate-thumbnail
   ```

   Result: the file contains the entry. See [fine-grained event permissions](../../../skills/usd-content-workspace-expert/references/develop-custom-notifications-adapter-permissions.md#fine-grained-permissions-for-your-own-event-types).

3. Reapply the consumer with the `helm upgrade` command in [Activate the consumer](notifications.md#activate-the-consumer).

   Result: `STATUS: deployed`.

4. Register the `generate-thumbnail` action and the `EventResourceId` resource type under `event-consumer-service` in the Permission Service [service metadata](../../../permissions/reference/permission-service/docs/service/docs/deployment.md#setting-up-service-metadata).

   Result: the `event-consumer-service` metadata lists both.

5. Add the `event-consumer-service:generate-thumbnail` policy on the intended resources.

   Result: the policy administrator lists this policy for the service identity.

Success: each row of the grant table has a policy with the service identity's object ID as principal. [Start the worker first](#start-the-worker-first) confirms the queue grants.

| If this fails | Recovery |
| --- | --- |
| A policy write returns `501 Not Implemented` or `401 Unauthorized`. | Follow [Permissions recovery](permissions.md#recover-from-a-failure). |
| The consumer upgrade in step 3 fails with `context deadline exceeded`. | Inspect `kubectl -n storage-apis get pods,events` as in [Connect to Kubernetes](troubleshooting.md#connect-to-kubernetes), then repeat step 3. |
| The worker later logs `PermissionDenied` on `CreateDurableQueue`. | Check the principal and the queue rows of the grant table. |

Use the [queue grant reference](../../../skills/usd-content-workspace-expert/references/deploy-thumbnails.md#notification-side-grants-do-these-first) before enabling automatic jobs. Deployment-wide queue access is inappropriate for individual users.

## Configure the conversion

Before you begin, complete [Grant access](#grant-access) and create the `thumbnails-client` Secret.

Edit `$VALUES/thumbnails.yaml`. Keep destination paths outside the watched prefix to avoid processing generated previews.

| Field | Type | Required here | Value and purpose |
| --- | --- | --- | --- |
| `thumbnailPathTemplate` | String | Yes | Full destination URI with address hash, dimensions, filename and encoding substitutions. Preserve the placeholders in the example. |
| `thumbnailSizes` | String | Yes | `256x256` requests one preview size. |
| `storage.endpoint` | String | Yes | Internal Storage gRPC host and port, `storage-service:8011`. |
| `notifications.eventConsumer.resourcePrefixes` | Array of URI strings | For automatic previews | Source folder URLs ending in `/`. |
| `notifications.eventConsumer.storageEventQueue.enabled` | Boolean | Yes | Initially `false`. Enable after the worker is subscribed. |

From the repository root, render the chart before installing. `thumbnailPathTemplate` is validated only when the service starts, not at render time.

```bash
# Run in a Bash terminal.
helm template thumbnail-service thumbnails/reference/thumbnail-service/helm/thumbnail-service \
  -n storage-apis -f "$VALUES/thumbnails.yaml" -f "$VALUES/images/thumbnails.yaml" > /dev/null && echo OK
```

Expect `OK`. A failed render prints `Error: execution error at (thumbnail-service/templates/deployment-worker.yaml:18:4):` followed by one of these messages:

| Message after the prefix | Fix |
| --- | --- |
| ``serviceIdentity: neither `clientCredentials.enabled` nor `accessTokenFile.enabled` is true; exactly one outbound auth mode must be set.`` | Set `serviceIdentity.clientCredentials.enabled: true`. |
| ``serviceIdentity: both `clientCredentials.enabled` and `accessTokenFile.enabled` are true; exactly one outbound auth mode must be set.`` | Set `serviceIdentity.accessTokenFile.enabled: false`. |
| `notifications.eventConsumer.resourcePrefixes is required: an empty resource-prefix filter binds a queue that receives nothing while every call still reports success` | Add the watched folder URL to `notifications.eventConsumer.resourcePrefixes`. |
| `thumbnailWorker.resources.limits.memory <value> (<bytes> bytes) is below the configured conversion budget` | Keep the chart's worker memory limit, `2304Mi`, or lower `workerRuntime.maxConcurrentConversions`. |

## Start the worker first

Before you begin, the render check in [Configure the conversion](#configure-the-conversion) must print `OK`, and the grants in [Grant access](#grant-access) must exist. Run from the repository root. Keep API clients idle during this first install.

```bash
# Run in a Bash terminal.
helm upgrade --install thumbnail-service thumbnails/reference/thumbnail-service/helm/thumbnail-service \
  -n storage-apis -f "$VALUES/thumbnails.yaml" -f "$VALUES/images/thumbnails.yaml" --wait
kubectl -n storage-apis rollout status deployment/thumbnail-service-thumbnail-task-worker
```

Require a ready worker and a `thumbnail-service-worker-` queue bound for `omni.thumbnail.generate` in RabbitMQ. For `PermissionDenied` on `CreateDurableQueue`, check the service identity and queue grants. If Helm stops with `context deadline exceeded`, inspect `kubectl -n storage-apis get pods,events` as in [Connect to Kubernetes](troubleshooting.md#connect-to-kubernetes). Do not submit work until the queue exists. A publish can succeed with no subscriber.

## Enable automatic previews

Start only after the worker is ready and its `thumbnail-service-worker-` queue is bound in RabbitMQ, as checked in [Start the worker first](#start-the-worker-first).

```bash
# Run in a Bash terminal.
helm upgrade thumbnail-service thumbnails/reference/thumbnail-service/helm/thumbnail-service \
  -n storage-apis -f "$VALUES/thumbnails.yaml" -f "$VALUES/images/thumbnails.yaml" \
  --set notifications.eventConsumer.storageEventQueue.enabled=true --wait
kubectl -n storage-apis rollout status deployment/thumbnail-service
```

Expect a ready deployment. If the upgrade fails with `context deadline exceeded` or the rollout fails, run `kubectl -n storage-apis describe deployment/thumbnail-service` and read the pod events, then rerun the upgrade with `storageEventQueue.enabled=false` to return to the previous state. Save the same `true` setting in your private file for later upgrades. Upload a new small PNG to the watched folder. Set `SOURCE_FILE` to its canonical address and `THUMBNAILS_URL` to the external HTTPS base URL. Use the writer's [private curl configuration](ingress.md#prepare-private-client-credentials).

```bash
# Run in a Bash terminal.
curl -q --config "${AUTH_CONFIG:?Set the writer curl file}" -fsSG \
  --data-urlencode "association_target_resource_address=${SOURCE_FILE:?Set the PNG address}" \
  "${THUMBNAILS_URL:?Set the thumbnail base URL}/v1alpha/thumbnails" |
  jq -e '.thumbnails | length > 0'
```

| Request or response field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `association_target_resource_address` | URI string | Yes | Original PNG address, query-encoded by curl. |
| `thumbnails` | Array | Yes | At least one entry after generation succeeds. |
| `thumbnail.resource_address` | URI string | Per result | Output address to retrieve through Storage. |

Expect `true` after conversion. Open the preview through [Navigator](navigator.md) and confirm it depicts the uploaded image.

| Symptom | Check |
| --- | --- |
| `jq` prints `false` and exits with status 1: the `thumbnails` list is empty. | The source event, worker queue and destination, in that order. Generation is asynchronous, so retry after the worker has had time to convert. |
| The preview object exists in the destination, but `jq` prints `false`. | The metadata update grants in [Grant access](#grant-access). |
| curl prints `curl: (22) The requested URL returned error: 401` or `403`. | The writer's token and read grant, as in [Check a request](troubleshooting.md#check-a-request). |

See [worker diagnostics](../../../skills/usd-content-workspace-expert/references/deploy-thumbnails.md#validate-the-outcome) and [Thumbnail API testing](../thumbnails.md).

<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(ecs-operations)=
# Operations

(ecs-operations-applying-configuration-changes)=
## Applying configuration changes

Edit your values file and upgrade the release, keeping every values file you installed with, in the same order:

```bash
helm lint ./event-consumer-service -f event-consumer-values.yaml
helm upgrade event-consumer-service ./event-consumer-service \
  --namespace storage-apis -f event-consumer-values.yaml
```

A change to a setting the pods read replaces the pods in a rolling update, and their clients reconnect. These include the service, broker, authentication (`principalSource`, `openId.*`) and telemetry settings, the permissions file, the `rabbitmq.managementApi` settings, `channelPoolAutoscaling.enabled`, and `replicaCount` (autoscaling off) or `channelPoolAutoscaling.maxReplicas` (autoscaling on).
Ingress settings, the broker policy definitions, test settings and the autoscaler's other settings take effect without restarting the service pods.

Pods read their Secrets at startup. After changing the `envSecretName` Secret or the `rabbitmq.managementApi.existingSecret.name` Secret (with `rabbitmq.managementApi.enabled: true`), run `helm upgrade`; it restarts the pods with the new values. If you deploy with `helm template` or a GitOps tool, which cannot see Secrets, run `kubectl rollout restart deployment/event-consumer-service -n storage-apis` instead. The policy Job reads its own Secret on every install and upgrade.

Check the result:

```bash
kubectl rollout status deployment/event-consumer-service -n storage-apis
kubectl logs -n storage-apis -l app.kubernetes.io/component=queue-policy --tail=50
```

The rollout completes, and the policy Job's log says each policy was `Applied` or `already matches`.

(ecs-operations-rollouts-and-pod-shutdown)=
## Rollouts and pod shutdown

A stopping pod (rollout, scale-down or node drain) shuts down in three steps:

1. **Settle** (`shutdown.settleDelaySeconds`, 15 s): the pod keeps serving normally while direct clients learn it is going away.
2. **Drain** (`shutdown.drainWindowSeconds`, up to 30 s): the pod reports not ready and refuses new non-durable streams, which the proxy retries on another pod. Open streams can finish.
3. **Stop** (up to about 10 s): streams still open are closed, and those clients reconnect to another pod.

`shutdown.terminationGracePeriodSeconds` (60 s) is Kubernetes' limit for all three, and the chart enforces:

```text
terminationGracePeriodSeconds >= settleDelaySeconds + drainWindowSeconds + 10
```

What to expect:

- A non-durable client that reconnects within 20 s (`rabbitmq.non_durable_queue_ttl_seconds`) misses no events. Durable queues keep buffering while their client reconnects.
- If clients hold idle REST/SSE streams, raise the grace period to about 70 s, or set `rabbitmq.consumer_liveness_poll_seconds` to 4 or less. Otherwise a pod can be killed before those streams close cleanly.
- Raising `settleDelaySeconds` does not help proxied clients; the proxy's retry policy covers them ({ref}`Capacity <ecs-capacity>`). A few REST calls can still get `503` during a rollout; clients should retry.

(ecs-operations-upgrading)=
## Upgrading

Upgrade with the same `helm upgrade` command and the new chart. Clients on each replaced pod reconnect. Read the steps for each version you upgrade past.

(ecs-operations-from-1-12-to-1-13)=
### From 1.12 to 1.13

Do these before you run `helm upgrade`:

1. **Optional: the service's access to the management API.** It is off by default, and then the upgrade needs no new credential. To have durable-queue filter updates replace the whole filter set, create a read-only user and turn it on ({ref}`Broker <ecs-broker-management-api>`). If your values already name `rabbitmq.managementApi.existingSecret.name`, also set `rabbitmq.managementApi.enabled: true`, or the service ignores that credential.
2. **Policy Job deadline.** Set `policyHook.activeDeadlineSeconds` to at least 270, or remove your override. Keep it below Helm's timeout (300 s by default).
3. **Your own dead-letter queue policies.** The chart applies `dead-letter-queue-limits` (priority 1) to the dead-letter queue, so a priority-0 policy of yours stops applying there. Copy its `message-ttl` and `max-length` into `policyHook.deadLetterPolicy.definition.messageTtlMs` and `maxLength`, then delete it after the upgrade ({ref}`Dead-letter queue <ecs-dead-letter-queue>`).
4. **Out-of-range values.** Pods refuse to start on out-of-range settings and name the setting in the log. Prefetch counts must be at most 65535. Delays and recheck intervals can't be negative. Autoscaler poll intervals must be above 0.
5. **Logs and telemetry.** Logs go to stdout only. Move `logging.level` to `observability.logging.level`, and `telemetry` to `observability.tracing` and `observability.metrics` ({ref}`Monitoring <ecs-monitoring>`). If `telemetry.enabled: true` is still in your values and both `observability` switches are off, telemetry turns on.
6. **Vhost.** `policyHook.managementApi.vhost` is optional. If you set it and your `rabbitmq_uri` writes the vhost with a leading slash (`amqp://host//prod`), set it to `/prod`, or leave it empty.
7. **Tell client developers.** Every durable-queue filter update should send `current_filter_groups` equal to the client's stored record of the queue's filters, whether or not the management API is on ({api-guide}`Notifications API guide <consuming-events.html>`).

The policy Job's user needs no new tag for 1.13: it keeps `policymaker` (`administrator` also works). The user in `rabbitmq_uri` needs no change. `set_user_tags` replaces a user's tags, so list every tag it keeps. {ref}`Broker <ecs-broker>` lists each user's tag and permissions.

After the upgrade, run the checks under {ref}`Applying configuration changes <ecs-operations-applying-configuration-changes>`. The policy Job log should also have no WARNING saying a policy `also matches the dead-letter queue`.

(ecs-operations-from-1-11-to-1-12)=
### From 1.11 to 1.12

- **Browser access.** For direct access without the chart's ingress, the REST API answers browsers only from the origins in `service.rest.corsAllowOrigins`. Add your web apps' origins there before you upgrade.

(ecs-operations-upgrading-rabbitmq-to-4-3)=
### Upgrading RabbitMQ to 4.3

RabbitMQ 4.3 refuses the non-durable queues that releases before 1.13 create. Upgrade in this order:

1. Upgrade the Event Aggregation Service to 1.8.0 or later. With an earlier one, publishing to non-durable queues is slower.
2. Upgrade every Event Consumer Service pod to 1.13.0 or later.
3. Check the broker for leftover queues:

   ```bash
   curl -u <user>:<password> https://<broker-management-host>/api/deprecated-features/used
   ```

   If the output lists `transient_nonexcl_queues`, wait for the old streams to end, or delete the queues named `event-queue:<id>:nd` whose `durable` is `false`. Repeat until it is gone.
4. Upgrade the broker.

(ecs-operations-from-releases-before-1-11)=
### From releases before 1.11

Releases before 1.11 named durable queues differently, and later releases can't reach those queues. In a maintenance window:

1. Save each client's queue id and filters, making each id unique across the deployment. Pause publishers and let clients drain the old queues.
2. Stop the old consumers, upgrade, and check that the policy Job succeeds.
3. Recreate each queue with `CreateDurableQueue`, using its saved id and filters. First delete any empty classic queue already at the new name.
4. Check the new queues' bindings, reconnect clients, resume publishers, and delete the old empty queues.

(ecs-operations-rolling-back)=
## Rolling back

```bash
helm history event-consumer-service -n storage-apis
helm rollback event-consumer-service <revision> -n storage-apis
```

The pods restart, and clients reconnect; check with `kubectl rollout status` as above. A rollback does not run the policy Job, so the broker keeps the last-applied policies. Don't roll back below 1.13 once the broker runs RabbitMQ 4.3: non-durable streams fail there.

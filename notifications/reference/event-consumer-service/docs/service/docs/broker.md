<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(ecs-broker)=
# Broker

The service reads events from the RabbitMQ broker the Event Aggregation Service publishes to.
Both services must use the same broker and vhost (a vhost is an isolated set of queues, exchanges and permissions inside one broker).

(ecs-broker-requirements)=
## Requirements

- **RabbitMQ 4.1.5 or later.** On 4.0.5 through 4.1.4, a policy with a negative `delivery-limit` stops idle queues from ever expiring. The chart refuses negative values; never use one in a policy of your own.
- **The management plugin**, with its HTTP API reachable from the chart's policy Job, and from the service pods if you {ref}`turn that on <ecs-broker-management-api>`.
- **Persistent storage**, or a broker restart loses durable queues and their messages.
- **Three nodes for production.** Durable queues are quorum queues, which copy each message to several nodes and survive one node failing.

For example, in the Bitnami RabbitMQ chart's values:

```yaml
persistence:
  enabled: true
replicaCount: 3
clustering:
  enabled: true
```

Managed brokers work on plans that expose the management API and allow your own policies, usually dedicated plans; shared plans' limits are too low.
To upgrade the broker to RabbitMQ 4.3, follow the order on {ref}`Operations <ecs-operations>`.

(ecs-broker-scaling-to-a-cluster)=
### Scaling a single-node broker to a cluster

Adding nodes does not copy existing quorum queues to them.

1. Scale the broker to three nodes and wait until `rabbitmqctl cluster_status` shows all three running.
2. If durable queues exist, run this once per new node, using the node name `cluster_status` shows:

   ```bash
   rabbitmq-queues grow "<new-node-name>" all
   ```

3. Check the `events.dlq` queue's page in the management UI: it lists three members.

(ecs-broker-what-the-service-creates)=
## What the service creates

| Name in the broker | Type | Created |
|---|---|---|
| `events` | Topic exchange | At startup, if missing |
| `events.dlx` | Direct exchange | At startup; durable queues send dead letters here |
| `events.dlq` | Quorum queue | At startup; the {ref}`dead-letter queue <ecs-dead-letter-queue>` |
| `event-queue:<queue-id>` | Quorum queue | When a client creates a durable queue |
| `event-queue:<token>:nd` | Classic queue | Per non-durable stream; deleted 20 s after the stream ends (`rabbitmq.non_durable_queue_ttl_seconds`) |
| `event-queue-limits`, `dead-letter-queue-limits` | Policies | By the chart's {ref}`policy Job <ecs-broker-policies>` |

Events are non-persistent messages.
Quorum queues keep them across a broker restart; a non-durable queue lives on one node and loses its waiting events if that node restarts.

(ecs-broker-credentials)=
## Broker users

| User | Needs | Stored in | Used by |
|---|---|---|---|
| Application | Configure, write and read permission on the vhost | `rabbitmq_uri` in the `envSecretName` Secret ({ref}`Deployment <ecs-deployment>`) | Service pods, over AMQP |
| Policy | `policymaker` tag; a permission entry on the vhost with empty patterns | Secret named in `policyHook.managementApi.existingSecret.name` | The policy Job only |
| Read-only management | `management` tag; a permission entry on the vhost with empty patterns | Secret named in `rabbitmq.managementApi.existingSecret.name` | Service pods, only with `rabbitmq.managementApi.enabled: true` |

One application user with full permissions on the vhost serves both services.

(ecs-broker-management-api)=
### Service access to the management API

`rabbitmq.managementApi.enabled` decides whether the service pods read the management API themselves:

- **`false` (the default).** The service needs no management credential. A durable-queue filter update removes only the filters the client's record names; a filter the record misses stays, and keeps delivering events. Nothing warns, when a durable consumer connects, that it lacks a storage permission its filters need; each event refused for it is still logged. Nothing warns about a dead-letter queue with no delivery limit, which it has when the chart's dead-letter policy is not in force.
- **`true`.** A filter update replaces the queue's whole filter set, and both warnings are logged. The pods need the read-only user below and must reach the management API.

Turn it on when your clients cannot keep an exact record of each queue's filters.
Either way, clients should send that record with every update ({api-guide}`Notifications API guide <consuming-events.html>`).
Changing the value rolls the pods; during the rollout, pods in both modes serve updates, and every queue keeps its filters.

To turn it on, create the read-only user and its Secret (on a managed broker, use its management UI):

```bash
rabbitmqctl add_user <reader-user> <reader-password>
rabbitmqctl set_user_tags <reader-user> management
rabbitmqctl set_permissions -p <vhost> <reader-user> '' '' ''
kubectl create secret generic event-consumer-rabbitmq-reader -n <namespace> \
  --from-literal=username=<reader-user> --from-literal=password=<reader-password>
```

Then set:

```yaml
rabbitmq:
  managementApi:
    enabled: true
    existingSecret:
      name: event-consumer-rabbitmq-reader
```

The pods use `rabbitmq.managementApi.baseUrl`, or `policyHook.managementApi.baseUrl` when that is empty.
The read-only and policy Secrets must differ; the chart refuses to render otherwise.

(ecs-broker-policies)=
## Broker policies

On every install and upgrade, a Job applies two policies through the management API:

- `event-queue-limits` bounds every durable queue.
- `dead-letter-queue-limits` keeps returned dead letters from being deleted ({ref}`Dead-letter queue <ecs-dead-letter-queue>`).

Policies reach existing queues, so a changed value takes effect on `helm upgrade`.
If the Job fails, the release fails; pods may already be running, so fix the cause before clients use durable queues.
Set these before installing:

```yaml
policyHook:
  managementApi:
    baseUrl: http://rabbitmq.<namespace>.svc.cluster.local:15672
    existingSecret:
      name: <policy-secret>
```

A managed broker usually serves the API over HTTPS on port 443.
The policies go to the vhost in `rabbitmq_uri`; setting `policyHook.managementApi.vhost` as well makes the Job fail if they differ.
Check the Job after each install or upgrade:

```bash
kubectl logs -n <namespace> \
  -l app.kubernetes.io/instance=event-consumer-service,app.kubernetes.io/component=queue-policy \
  --tail=-1
```

Success is one line per policy beginning `Applied` or containing `already matches`.
A failure logs an ERROR beginning `Failed to apply` ({ref}`Troubleshooting <ecs-troubleshooting>`).

| Setting | Default | Adjust when |
|---|---|---|
| `policyHook.policy.definition.deliveryLimit` | `10` | See {ref}`Redelivery limit <ecs-broker-redelivery-limit>`. |
| `policyHook.policy.definition.messageTtlMs` | `86400000` (24 h) | Events must wait longer for absent clients. Older events are dead-lettered. |
| `policyHook.policy.definition.maxLength` | `100000` | Queues must hold larger backlogs. The oldest overflow is dead-lettered. |
| `policyHook.policy.definition.overflow` | `drop-head` | Keep it; `reject-publish` can fail other consumers' publishes. |
| `policyHook.policy.definition.expiresMs` | `86400000` (24 h) | See {ref}`Idle durable-queue expiry <ecs-broker-idle-expiry>`. |
| `policyHook.policy.definition.consumerTimeoutMs` | `null` (broker's 30 min) | See {ref}`Acknowledgement timeout <ecs-broker-ack-timeout>`. |
| `policyHook.activeDeadlineSeconds` | `270` | Keep at least 270 and below Helm's `--timeout` (300 s by default). |

The chart refuses `null` for `deliveryLimit`, `messageTtlMs` and `maxLength`, and `0` for `messageTtlMs` and `maxLength`.

(ecs-broker-managing-policies-yourself)=
### Managing the policies yourself

Set `policyHook.enabled: false` only if you manage broker policies yourself, and apply equivalent policies before clients use durable queues.
Without them, durable queues have no length, age or idle limit, and returned dead letters are deleted after 20 returns.
Turning the hook off leaves its earlier policies in force; remove one with `rabbitmqctl clear_policy -p <vhost> event-queue-limits` or the management UI's Policies page.

RabbitMQ applies only one regular policy to a queue, so a second policy matching the same queues replaces ours instead of adding to it.
Put extra bounds in the chart's values instead.

(ecs-broker-idle-expiry)=
## Idle durable-queue expiry

The broker deletes a durable queue with no consumer for `expiresMs` (24 h by default), discarding its messages.
Only an attached consumer keeps a queue alive.
A returning client gets `NOT_FOUND` (gRPC) or `404` (REST) and must recreate the queue from its stored ID and filters ({api-guide}`Notifications API guide <consuming-events.html>`).

Raise `expiresMs` for clients idle longer by design, such as weekly jobs, and keep it at least `messageTtlMs`.
`null` keeps queues until deleted, so abandoned queues accumulate.
A changed policy restarts every queue's idle clock, so abandoned queues go one full window after the upgrade.

(ecs-broker-redelivery-limit)=
## Redelivery limit

A message is dead-lettered after more than `deliveryLimit` redeliveries (10 by default).
Client nacks (requests to redeliver), client disconnects and broker channel drops all count.
A client that nacks in a tight loop dead-letters messages within a second; if many dead letters show `REASON_DELIVERY_LIMIT`, ask its owners to back off before nacking.
`policyHook.deadLetterPolicy.definition.deliveryLimit` must stay above this value.

(ecs-broker-ack-timeout)=
## Acknowledgement timeout

The broker cancels a durable consumer that leaves a message unacknowledged longer than `consumerTimeoutMs`, and requeues its messages.
The client's stream ends with an error and the client reconnects.

```yaml
policyHook:
  policy:
    definition:
      consumerTimeoutMs: 300000
```

Use at least `300000` (5 minutes), and more than 20 times your slowest client's per-message processing time (20 is `rabbitmq.durable_consumer_prefetch_count`).
Too low a value cancels healthy slow consumers repeatedly; the chart refuses values below `60000`.

(ecs-broker-memory-sizing)=
## Memory sizing

Size each node's memory as (baseline + 32 kB × non-durable streams on the node) ÷ 0.6.
Measure the baseline under real load; durable-queue backlogs dominate it.
32 kB assumes the default `rabbitmq.channel_prefetch_count` of 15, and 0.6 is RabbitMQ's default memory high watermark.

| Streams across the fleet | Broker | Stream memory per node | `rabbitmq.broker_stream_memory_budget_mib` |
|---|---|---|---|
| ~1,000 | 3 nodes | ~11 MB | `256` |
| ~12,000 | 3 nodes | ~129 MB | `1024` (default) |
| ~30,000 | 3 larger nodes | ~321 MB | Above `1024` |

**Example:** 12,000 streams on 3 nodes with a 1 GB baseline need (1 GB + 4,000 × 32 kB) ÷ 0.6 ≈ 1.9 GB per node.
Add headroom for reconnect bursts: a dropped stream's queue keeps filling for up to 20 s until its client reconnects.

At the memory alarm the broker blocks publishing, not delivery.
Keep `rabbitmq.broker_stream_memory_budget_mib` below the broker's real memory ({ref}`Capacity <ecs-capacity>`).

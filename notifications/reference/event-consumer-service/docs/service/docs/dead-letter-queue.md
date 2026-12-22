<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(ecs-dead-letter-queue)=
# Dead-letter queue

A dead-letter queue holds messages that a queue gave up delivering, so an operator can inspect them and replay or discard each one.
The service keeps one for the whole deployment, the quorum queue `events.dlq`.
Only durable queues send messages to it; non-durable streams never do.

(ecs-dead-letter-queue-what-lands-there)=
## What lands there

Each dead letter carries a reason and the queue it came from (its origin queue).

| Reason | Meaning | Usual cause |
|---|---|---|
| `REASON_DELIVERY_LIMIT` | Redelivered more than `policyHook.policy.definition.deliveryLimit` times | A client nacking in a tight loop, or a message its client can never process |
| `REASON_EXPIRED` | Older than `policyHook.policy.definition.messageTtlMs` | A slow or absent consumer |
| `REASON_MAXLEN` | Pushed out of a full queue (`policyHook.policy.definition.maxLength`) | A backlog larger than the queue's bound |
| `REASON_UNSPECIFIED` | Published straight to `events.dlx`, so it has no origin queue | Something other than the service published it |

Some messages never reach it:

- Messages in a durable queue that the broker deletes after its idle expiry are discarded ({ref}`Broker <ecs-broker>`).
- A message whose body is not a JSON object is removed from the queue the service consumes it from, with a WARNING beginning `Dropped a delivery whose body is not a UTF-8 JSON object`. Publish only through the Event Aggregation Service.

(ecs-dead-letter-queue-bounds)=
## Bounds

| Setting | Default | Adjust when |
|---|---|---|
| `rabbitmq.dead_letter_queue_message_ttl_ms` | `1209600000` (14 days) | You need longer to triage. Set before the first install. |
| `rabbitmq.dead_letter_queue_max_length` | `1000000` | Dead letters must use less broker memory and disk. Set before the first install. The oldest is dropped when full. |
| `policyHook.deadLetterPolicy.definition.deliveryLimit` | `1000000000` | Rarely. It keeps a returned dead letter from being deleted, and must exceed the durable queues' `deliveryLimit`. |

Dead letters that expire or are pushed out are gone for good, so watch the depth of `events.dlq` in your broker monitoring and triage before it fills ({ref}`Monitoring <ecs-monitoring>`).

With `rabbitmq.managementApi.enabled: true`, when a dead-letter session opens on a queue with no delivery limit, the service logs a WARNING beginning `Dead-letter queue has no delivery limit of its own`.
Keep `policyHook.deadLetterPolicy.enabled: true`, or apply one policy carrying `delivery-limit` to `events.dlq` yourself.

(ecs-dead-letter-queue-retuning)=
## Retuning the bounds

The TTL and maximum length are fixed when the service first creates the queue.
After a change, every pod logs an ERROR beginning `Dead-letter queue argument mismatch` and keeps using the existing queue.

**To lower a bound**, set `policyHook.deadLetterPolicy.definition.messageTtlMs` or `maxLength` and run `helm upgrade`.
The policy reaches the live queue, but can only lower a bound.
Do not add a policy of your own for this: it would replace the chart's.

**To raise a bound**, recreate the queue in a maintenance window:

1. Set the new `rabbitmq.dead_letter_queue_*` values and run `helm upgrade`. The pods log the mismatch ERROR.
2. Pause publishing, for example by scaling the Event Aggregation Service to zero.
3. Replay the dead letters you need and discard the rest ({ref}`below <ecs-dead-letter-queue-runbook>`).
4. Confirm the queue is empty: `rabbitmqctl list_queues -p <vhost> name messages` shows `0` for `events.dlq`.
5. Delete it with `rabbitmqctl delete_queue -p <vhost> events.dlq`, or on a managed broker with a user that has configure permission on the vhost (the chart's two management users cannot delete queues):

   ```bash
   curl -u "<user>:<password>" -X DELETE \
     "https://<broker-host>/api/queues/<vhost-urlencoded>/events.dlq"
   ```

6. Restart the service so it creates the queue with the new bounds:

   ```bash
   kubectl rollout restart deployment/event-consumer-service -n storage-apis
   kubectl rollout status deployment/event-consumer-service -n storage-apis
   ```

7. Resume publishing.

Durable-queue messages that expire between steps 5 and 6 are lost, so keep that gap short.
The new pods log no mismatch ERROR, and the queue's page in the management UI shows the new `x-message-ttl` and `x-max-length`.

(ecs-dead-letter-queue-runbook)=
## Inspecting, replaying and discarding

Operators manage dead letters with the gRPC call `ManageDeadLetteredEvents` on the service's gRPC port (`service.grpc.port`, default 50051).
There is no REST equivalent.
Server reflection is on by default (`service.grpc.reflectionEnabled`), so a client such as `grpcurl` needs no proto files.
The {api-guide}`Notifications API guide <consuming-events.html>` describes the session, and its {api-guide}`API reference <api-reference.html>` lists every field.

1. Open the stream with the caller's bearer token and send an empty first message, `{}`.
2. The service streams dead letters. Read each one's `reason`, `origin_queue` and `delivery_tag`.
3. Act on each by its tag, on the same stream: `{"actions": [{"deliveryTag": "42", "action": "ACTION_REPLAY"}]}`.
4. Check the `actionOutcome` the service returns for each tag.

For example, with `grpcurl` through a port-forward to a pod (type each message on its own line, then end input). Through the TLS ingress, drop `-plaintext` and use `<grpc-host>:443`.

```bash
kubectl port-forward -n storage-apis deployment/event-consumer-service 50051:50051
grpcurl -plaintext -H 'authorization: Bearer <token>' -d @ localhost:50051 \
  nvidia.omniverse.notifications.consumer.v1beta.EventConsumerService/ManageDeadLetteredEvents
```

| Action | Effect | Success outcome |
|---|---|---|
| `ACTION_REPLAY` | Publishes the message back to its origin queue, then removes it from the dead-letter queue | `OUTCOME_REPLAYED` |
| `ACTION_DISCARD` | Deletes it permanently | `OUTCOME_DISCARDED` |
| `ACTION_LEAVE` | Returns it to the dead-letter queue | `OUTCOME_LEFT` |

Expect these while you work:

- A delivery tag is valid only on the stream that delivered it.
- Messages you do not act on return to the queue when the stream closes.
- A session holds at most `rabbitmq.dead_letter_browse_prefetch_count` (10) unsettled dead letters, and receives no more until you act on some.
- A left message can come straight back on the same session.
- A message whose body is not an event shows `undecodable_body`; discard or leave it, because a replay is refused (`OUTCOME_REPLAY_REFUSED`).
- `OUTCOME_REPLAYED` confirms the broker took the message, not that a client processed it. A replay that can't be confirmed returns `OUTCOME_REPLAY_FAILED` and keeps the message.
- While access records are on, replays and discards are recorded ({ref}`Access records <ecs-access-logs-count>`).

(ecs-dead-letter-queue-triage)=
### Triage by reason

- **`REASON_DELIVERY_LIMIT`:** a replay fails again unless the client's problem is fixed. Fix it first, or discard the message.
- **`REASON_EXPIRED` or `REASON_MAXLEN`:** clear the backlog or raise the bound first, and confirm the client still wants old events.
- **`REASON_UNSPECIFIED`:** there is no origin queue to replay to; discard it.

After replaying, watch the origin queue and the dead-letter queue for the same messages coming back.

(ecs-dead-letter-queue-origin-deleted)=
### When the origin queue is gone

Replaying to a durable queue that was deleted returns `OUTCOME_ORIGIN_QUEUE_DELETED` and keeps the message in the dead-letter queue.
Once the client recreates its queue with the same ID, replay again.
Replay always goes to the queue named in `origin_queue`, so check that the recreated queue belongs to the intended client.

(ecs-dead-letter-queue-permission)=
## Granting access

With `permissions.enabled: true`, the call needs `event-consumer-service:inspect-and-replay-all-dlq`; callers without it get `PERMISSION_DENIED` when the stream opens.
It covers the whole dead-letter queue, also when per-queue authorization is on.
With `permissions.enabled: false`, the default, anyone who can reach the service can manage dead letters; enable it before exposing the service.
See {ref}`Authentication and permissions <ecs-authentication>` to grant the permission.

<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(eas-broker)=
# Broker

The service publishes every event to a RabbitMQ broker, which the Event Consumer Service reads from.
Both services must use the same broker and vhost.
Use a broker that meets the Event Consumer Service's requirements ({ecs-guide}`Broker <broker.html>`).
This page lists what the Event Aggregation Service needs on top of that.

(eas-broker-access)=
## Broker user and vhost

The service connects with the user, password, host and vhost in the `rabbitmq_uri` Secret ({ref}`Deployment <eas-deployment-secrets>`).
At startup it creates the `events` exchange (a durable topic exchange) in that vhost if it does not exist, and then publishes to it.
The user therefore needs configure and write permission on the `events` exchange.
The Event Consumer Service's user needs more; a user with full permissions on the vhost serves both.

If the broker is unreachable at startup, the service exits and Kubernetes restarts it, so the pod shows `CrashLoopBackOff` until the broker is reachable.
Check the Secret and the broker as {ref}`Troubleshooting <eas-troubleshooting-startup>` describes.
After startup, the service reconnects on its own if the connection drops; publishes fail while it is down.

(eas-broker-message-size)=
## Message size

The broker refuses messages larger than its `max_message_size` (RabbitMQ's default is 16 MiB).
A published message can be larger than the request that carried it, because the service escapes non-ASCII text and adds fields.
At the default `rest.maxRequestBytes` of 4 MiB, a request can publish as roughly 12 MiB.

Keep `rest.maxRequestBytes` well under the broker's limit, and raise both together if you need larger requests.
Test with your largest events before raising either.

(eas-broker-persistence)=
## Events and broker restarts

The service publishes events as non-persistent messages.
Whether events survive a broker restart depends on the queues the Event Consumer Service uses: classic queues lose their waiting events, quorum queues keep them.
See the Event Consumer Service's {ecs-guide}`Broker <broker.html>` page for the queue types.

(eas-broker-credentials)=
## Changing broker credentials

To change the broker password, update the `rabbitmq_uri` key in the Secret, then restart the pods:

```bash
kubectl rollout restart deployment/event-aggregation-service -n storage-apis
```

The service reads the Secret only at startup.
A `helm upgrade` also restarts the pods when the Secret has changed.

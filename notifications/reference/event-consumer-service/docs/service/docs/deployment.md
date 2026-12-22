<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(ecs-deployment)=
# Deployment

This page installs the Event Consumer Service from its Helm chart and checks that it works.
The examples use the namespace `storage-apis`, the release name `event-consumer-service` and a broker vhost named `notifications`; substitute your own.

(ecs-deployment-prerequisites)=
## Prerequisites

- A Kubernetes cluster that supports gRPC probes (1.24 or later), Helm 3 and `kubectl`.
- A RabbitMQ broker that meets the requirements on {ref}`Broker <ecs-broker>`: use RabbitMQ 4.1.5 or later.
  Durable queues need broker persistence; production needs a 3-node cluster.
- The broker's management HTTP API, reachable from the cluster.
  A policy Job that runs on every install and upgrade calls it, and so do the service pods if you turn on {ref}`their access to it <ecs-broker-management-api>`.
- An NGC API key with access to the chart and image, and an image pull Secret for `nvcr.io`.
- For clients outside the cluster: Contour 1.14 or later, a DNS name and a TLS certificate.
- Optional: the permission service, the Storage API, and Redis or Valkey ({ref}`Event Consumer Service <ecs-index>`).

(ecs-deployment-inputs)=
## Required inputs

Every install needs these three inputs; without them the chart refuses to render or the pods cannot start:

1. **The broker Secret**, named in `envSecretName`, with the key `rabbitmq_uri`.
2. **A policymaker credential** for the policy Job, in a Secret named in `policyHook.managementApi.existingSecret.name`.
3. **The management API's base URL** in `policyHook.managementApi.baseUrl`.

The service pods need no management credential unless you turn on their access to the management API ({ref}`Broker <ecs-broker-management-api>`).
The policy Job applies two RabbitMQ policies that bound the durable queues and the dead-letter queue ({ref}`Broker <ecs-broker>`).
`policyHook.managementApi.vhost` is optional: the Job uses the vhost in `rabbitmq_uri`.
If you set it, it must match that vhost.

(ecs-deployment-secrets)=
## Create the Secrets

If your broker setup already created these users and Secrets, skip to the check at the end of this section.
The service reads the broker address from a Kubernetes Secret.
Its key must be `rabbitmq_uri`, in the form `amqp://<user>:<password>@<host>:<port>/<vhost>`:

```bash
kubectl create secret generic event-services-env --namespace storage-apis \
  --from-literal=rabbitmq_uri='amqp://rabbitmq-user:<password>@rabbitmq:5672/notifications'
```

Name that Secret in `envSecretName` (the chart's default name is `event-consumer-env`).
The Event Aggregation Service can read the same Secret.
With `redis.enabled: true`, add a `redis_uri` key to it.

Next, create the policy Job's user, with the `policymaker` tag and a permission entry on the vhost with empty patterns, and its Secret.
{ref}`Broker <ecs-broker>` describes the user's rights.

```bash
rabbitmqctl add_user <policy-user> <policy-password>
rabbitmqctl set_user_tags <policy-user> policymaker
rabbitmqctl set_permissions -p notifications <policy-user> '' '' ''
kubectl create secret generic rabbitmq-policy-credentials --namespace storage-apis \
  --from-literal=username=<policy-user> --from-literal=password=<policy-password>
```

The image pull Secret is the one your other Omniverse services use, for example `ngcpull-secret`.

Check that the Secrets exist:

```bash
kubectl get secret event-services-env rabbitmq-policy-credentials -n storage-apis
```

(ecs-deployment-pull)=
## Pull the chart

First set the `NGC_API_KEY` environment variable to your NGC API key; the command reads the key from it.

```bash
helm fetch https://helm.ngc.nvidia.com/nvidia/omniverse/charts/event-consumer-service-<version>.tgz \
  --username='$oauthtoken' --password="${NGC_API_KEY}"
tar -xvf event-consumer-service-<version>.tgz
```

(ecs-deployment-values)=
## Write a values file

Create `event-consumer-values.yaml`.
This starting point runs without authentication, which suits a first test install only:

```yaml
image:
  pullSecrets:
    - name: ngcpull-secret

envSecretName: event-services-env

policyHook:
  managementApi:
    baseUrl: http://rabbitmq:15672
    existingSecret:
      name: rabbitmq-policy-credentials

# Tokenless start. Set up authentication before production use.
principalSource: disabled
permissions:
  enabled: false
```

The base URL is the scheme, host and port of the management API, such as `http://rabbitmq.<namespace>.svc.cluster.local:15672`.
A managed broker often serves it over HTTPS on port 443, so do not assume port 15672.

Before production, choose an authentication mode and turn on permission checks ({ref}`Authentication and permissions <ecs-authentication>`).
Decide two things before the first install: `openId.principalIdClaim`, which must match the Event Aggregation Service's, and the dead-letter queue's bounds, which apply only when the queue is first created ({ref}`Dead-letter queue <ecs-dead-letter-queue>`).
Review capacity ({ref}`Capacity <ecs-capacity>`) and turn on telemetry ({ref}`Monitoring <ecs-monitoring>`).

(ecs-deployment-install)=
## Install

```bash
helm lint ./event-consumer-service -f event-consumer-values.yaml
helm upgrade --install event-consumer-service ./event-consumer-service \
  --namespace storage-apis -f event-consumer-values.yaml
```

The chart checks your settings when it renders.
A missing or invalid value fails the install with a message that names the setting.
Helm then runs the policy Job, which applies the broker policies; if the Job fails, the release fails ({ref}`Troubleshooting <ecs-troubleshooting>`).

(ecs-deployment-verify)=
## Check that it works

```bash
kubectl rollout status deployment/event-consumer-service -n storage-apis
kubectl get pods -n storage-apis
kubectl port-forward -n storage-apis deployment/event-consumer-service 8000:8000
```

Expect `event-consumer-service` pods and one `event-consumer-service-autoscaler` pod, all `Running`.
A new install starts with one service pod, and the autoscaler raises it to `channelPoolAutoscaling.minReplicas` (default 3).

In another terminal:

```bash
curl --fail http://localhost:8000/api/v1beta/health
```

Expect `{"status":"healthy"}`; the health check needs no token.
To confirm the broker policies, on a self-hosted broker:

```bash
kubectl exec -n storage-apis rabbitmq-0 -- rabbitmqctl list_policies -p notifications
```

Expect `event-queue-limits` and `dead-letter-queue-limits` in the list.

(ecs-deployment-smoke-tests)=
## Run the smoke tests

The chart ships six smoke tests, three over REST and three over gRPC.
They test this service alone, with no publisher:

- Create a durable queue and delete it. Over gRPC, the test also opens a consume stream on it.
- Create a durable queue, update its filters, and delete it.
- Open a non-durable stream and check that it returns a reconnect token.

With `tests.enabled: true` they run on every `helm install` and `helm upgrade`, and `helm test` runs them on demand:

```bash
helm upgrade --install event-consumer-service ./event-consumer-service \
  --namespace storage-apis -f event-consumer-values.yaml --set tests.enabled=true
helm test event-consumer-service -n storage-apis
```

Expect `Phase: Succeeded` for the test.
The test Job stays for 15 minutes (`tests.ttlSecondsAfterFinished`) so you can read its log with `kubectl logs`.

When authentication is on, give the test pod credentials it can exchange for a token.
Store them in a Secret and point `tests.auth` at it:

```bash
kubectl create secret generic smoke-test-auth --namespace storage-apis \
  --from-literal=microsoft-url='https://login.microsoftonline.com/<tenant-id>/v2.0/.well-known/openid-configuration' \
  --from-literal=credentials='<client-id>:<client-secret>' \
  --from-literal=scope='<scope>'
```

```yaml
tests:
  enabled: true
  auth:
    microsoftUrl:
      valueFrom: {secretKeyRef: {name: smoke-test-auth, key: microsoft-url}}
    credentials:
      valueFrom: {secretKeyRef: {name: smoke-test-auth, key: credentials}}
    scope:
      valueFrom: {secretKeyRef: {name: smoke-test-auth, key: scope}}
smokeTest:
  image:
    pullSecrets:
      - name: ngcpull-secret
```

`microsoftUrl` is your identity provider's OpenID discovery URL.
If a sidecar in your cluster writes a token file instead, use `tests.serviceIdentity.accessTokenFile` (described in the chart's `values.yaml`), not `tests.auth`.
With permission checks on, grant the test's identity `create-durable-queues`, `consume-durable-queues` and `delete-durable-queues`.
With per-queue authorization on, the grants must cover queue IDs that start with `smoke-test-`.
With `service.rest.enabled: false`, also set `tests.runRestTests: false`.

(ecs-deployment-ingress)=
## Expose the service outside the cluster

Inside the cluster, clients reach the service at `event-consumer-service:50051` (gRPC) and `:8000` (REST).
To expose it through Contour, set `httpProxy.enabled: true` and the host name:

```yaml
httpProxy:
  enabled: true
  fqdn:
    host: event-consumer
    domain: example.com
  tls:
    enabled: true
    secretName: event-consumer-tls
```

REST is then served at `event-consumer.example.com` and gRPC at `grpc.event-consumer.example.com`.
The ingress answers browsers with its own CORS policy, which allows any origin by default.
To restrict browser access, set `httpProxy.corsPolicy.allowOrigin` to your web apps' origins.
To put your Envoy auth extension in front of both routes, set `openId.enabled: true`.
Through the proxy, a stream lasts at most 4 hours; clients then reconnect.

Check the routes:

```bash
kubectl get httpproxy -n storage-apis
```

Expect both proxies with the status `valid`.

(ecs-deployment-discovery)=
## Register with Discovery

To list the service in the Auto Discovery Service, add:

```yaml
service:
  annotations:
    discovery.omniverse.nvidia.com/enabled: "true"
```

This needs an installed Auto Discovery Service and `service.grpc.capabilitiesEnabled: true` (the default).
Without the annotation, give clients the service's address directly.

(ecs-deployment-with-aggregation)=
## Deploying with the Event Aggregation Service

The two services work as a pair. Keep these the same in both values files:

- The broker and vhost in the `rabbitmq_uri` Secret.
- `principalSource` and the identity provider settings, so a caller is the same user on both sides.
- `openId.principalIdClaim`. Keep it stable; see {ref}`Principal identity claim <ecs-authentication-principal-claim>`.
- `permissions.endpoint`, when permission checks are on.

Install the broker first, then either service.
On RabbitMQ 4.3 or later, run Event Aggregation Service 1.8.0 or later; an earlier version makes publishing slower.

To check delivery end to end on a tokenless test install, open a stream through this service:

```bash
curl -N -G http://localhost:8000/api/v1beta/events/stream \
  -H 'Accept: text/event-stream' \
  --data-urlencode 'filter_groups=[{"event_type":"test.delivery","filters":[{"filter_type":"starts_with_greedy","resource_id":""}]}]'
```

Expect an `event: connected` line.
In another terminal, publish an event through the Event Aggregation Service, port-forwarded to local port 8001:

```bash
curl --fail -X POST http://localhost:8001/api/v1beta/events -H 'Content-Type: application/json' \
  -d '{"event":{"event_type":"test.delivery","message":{"hello":"world"},"occurred_at":"2026-01-01T00:00:00Z","resource":{"resource_id":"test/hello.txt"}}}'
```

The stream shows an `event: event` line carrying the message.
With authentication on, add `-H "Authorization: Bearer <token>"` to both commands.

(ecs-deployment-uninstall)=
## Uninstall

```bash
helm uninstall event-consumer-service -n storage-apis
```

This leaves the Secrets and the broker as they are.
Durable queues, the dead-letter queue and the two broker policies stay on the broker until you delete them.

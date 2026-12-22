<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(eas-deployment)=
# Deployment

This page installs the Event Aggregation Service from its Helm chart and checks that it works.
The examples use the namespace `storage-apis` and the release name `event-aggregation-service`; substitute your own.

(eas-deployment-prerequisites)=
## Prerequisites

- A Kubernetes cluster and Helm 3.
- A RabbitMQ broker that meets the Event Consumer Service's requirements ({ecs-guide}`Broker <broker.html>`).
  Both services must use the same broker and the same vhost.
  This service's own broker needs are on {ref}`Broker <eas-broker>`.
- An NGC API key with access to the chart and image, and an image pull Secret for `nvcr.io`.

(eas-deployment-secrets)=
## Create the Secrets

The service reads the broker address from a Kubernetes Secret.
Its key must be `rabbitmq_uri`, in the form `amqp://<user>:<password>@<host>:<port>/<vhost>`.
If that Secret already exists in this namespace, for example from the Event Consumer Service's deployment, skip this command:

```bash
kubectl create secret generic event-services-env --namespace storage-apis \
  --from-literal=rabbitmq_uri='amqp://rabbitmq-user:<password>@rabbitmq:5672/notifications'
```

Name that Secret in `envSecretName` (the chart's default name is `event-aggregation-env`).
The Event Consumer Service can read the same Secret.

The image pull Secret is the one your other Omniverse services use, for example `ngcpull-secret`.

(eas-deployment-pull)=
## Pull the chart

First set the `NGC_API_KEY` environment variable to your NGC API key; the command reads the key from it.

```bash
helm fetch https://helm.ngc.nvidia.com/nvidia/omniverse/charts/event-aggregation-service-<version>.tgz \
  --username='$oauthtoken' --password="${NGC_API_KEY}"
tar -xvf event-aggregation-service-<version>.tgz
```

(eas-deployment-values)=
## Write a values file

Create `event-aggregation-values.yaml`.
This starting point runs without authentication, which suits a first test install only:

```yaml
image:
  pullSecrets:
    - name: ngcpull-secret

envSecretName: event-services-env

# Tokenless start. Set up authentication before production use.
principalSource: disabled
permissions:
  enabled: false
```

Before production, choose an authentication mode and turn on permission checks ({ref}`Authentication <eas-authentication>`).
Review the request limit, capacity and shutdown settings on {ref}`Configuration <eas-configuration>`, and turn on telemetry ({ref}`Monitoring <eas-monitoring>`).

(eas-deployment-install)=
## Install

```bash
helm lint ./event-aggregation-service -f event-aggregation-values.yaml
helm upgrade --install event-aggregation-service ./event-aggregation-service \
  --namespace storage-apis -f event-aggregation-values.yaml
```

The chart checks your settings when it renders.
An invalid combination, such as permission checks with `principalSource: disabled`, fails the install with a message that names the setting.

(eas-deployment-verify)=
## Check that it works

```bash
kubectl rollout status deployment/event-aggregation-service -n storage-apis
kubectl logs deployment/event-aggregation-service -n storage-apis --tail=50
kubectl port-forward -n storage-apis deployment/event-aggregation-service 8001:8000
```

In another terminal:

```bash
curl --fail http://localhost:8001/api/v1beta/health
```

Expect `{"status":"healthy"}`.
This needs `rest.enabled: true` (the default) and no token.
It shows the service is up; the smoke tests below show it can publish.

(eas-deployment-smoke-tests)=
## Run the smoke tests

The chart ships smoke tests that publish one event and one batch over REST and over gRPC.
With `tests.enabled: true` they run on every `helm install` and `helm upgrade`, and `helm test` runs them on demand:

```bash
helm upgrade --install event-aggregation-service ./event-aggregation-service \
  --namespace storage-apis -f event-aggregation-values.yaml --set tests.enabled=true
helm test event-aggregation-service -n storage-apis
```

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
If your cluster provides tokens through a sidecar that writes a token file instead, use `tests.serviceIdentity.accessTokenFile` (described in the chart's `values.yaml`), not `tests.auth`.
With permission checks on, grant the test's identity `publish-event` on the event types `omni.storage.created` and `test.batch.publish`.
With `rest.enabled: false`, also set `tests.runRestTests: false`.

To check delivery end to end, subscribe through the Event Consumer Service and publish an event; see its {ecs-guide}`Deployment <deployment.html>` page.

(eas-deployment-ingress)=
## Expose the service outside the cluster

Inside the cluster, publishers reach the service at `event-aggregation-service:50051` (gRPC) and `:8000` (REST).
To expose it through Contour, set `httpProxy.enabled: true` and the host name:

```yaml
httpProxy:
  enabled: true
  fqdn:
    host: event-aggregation
    domain: example.com
  tls:
    enabled: true
    secretName: event-aggregation-tls
```

REST is then served at `event-aggregation.example.com` and gRPC at `grpc.event-aggregation.example.com`.
The ingress answers browsers with its own CORS policy, which allows any origin by default.
To restrict browser access, set `httpProxy.corsPolicy.allowOrigin` to your web apps' origins.
To put your Envoy auth extension in front of both routes, set `openId.enabled: true`.

(eas-deployment-discovery)=
## Register with Discovery

To list the service in the Auto Discovery Service, add:

```yaml
service:
  annotations:
    discovery.omniverse.nvidia.com/enabled: "true"
```

This needs an installed Auto Discovery Service and `service.grpc.capabilitiesEnabled: true` (the default).
Without the annotation, give clients the service's address directly.

(eas-deployment-with-consumer)=
## Deploying with the Event Consumer Service

The two services work as a pair. Keep these the same in both values files:

- The broker and vhost in the `rabbitmq_uri` Secret.
- `principalSource` and the identity provider settings, so a caller is the same user on both sides.
- `openId.principalIdClaim`. Keep it stable; see {ref}`Principal identity claim <eas-authentication-principal-claim>`.
- `permissions.endpoint`, when permission checks are on.

Install the broker first, then either service.

(eas-deployment-uninstall)=
## Uninstall

```bash
helm uninstall event-aggregation-service -n storage-apis
```

This leaves the Secrets and the broker as they are.
Events already in the broker stay there for the Event Consumer Service.

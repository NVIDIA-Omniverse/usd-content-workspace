<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Live Edit Service

Build the Live Edit server and its conformance client from the public ovlive source. Deploy the server to Kubernetes and verify that two authorized clients can edit the same base layer. Integrate the [ovlive client](https://github.com/NVIDIA-Omniverse/ovlive/tree/45670cc059d58170dab5d5025b94a999017dc513/client) in each participating application. The conformance client tests the service. Applications need their own live editing integration.

## Before you begin

Use the [build environment](build.md#prepare-the-build-host) with Git and Docker Buildx. Keep `IMAGE_PREFIX` and `IMAGES` from the workspace build. Run from the repository root. Use a separate checkout location readable by Docker. The following commands pin ovlive v0.2.0 and the Live Service v1alpha contract.

| Term | Meaning |
| --- | --- |
| ovlive | The [companion repository](https://github.com/NVIDIA-Omniverse/ovlive) with the Live Edit server and chart under `service/` and the client runtime under `client/`. |
| Live Service v1alpha contract | The gRPC service `nvidia.omniverse.live.v1alpha.LiveService` that clients call to create, join and edit sessions. |
| Base layer | The existing USD (Universal Scene Description) layer in Storage that a session edits. Live sessions never save into it; saving is the client application's job. |
| Valkey | The key-value store that holds the authoritative live state. You provide it; the chart does not install it. |
| AOF | Valkey append-only file persistence, enabled with `appendonly yes`. |
| Checkpoint adapter | Where Live Edit writes backups of live state: `StorageApi`, `LocalDisk` or `Disabled`. |
| Durability guard | Startup check that refuses to start without durable state: Valkey reports `appendonly no` with checkpoints off, or checkpoints are on with the `Disabled` adapter. |
| Conformance profile | The case set the conformance image runs, selected with `--profile`. This page uses `deployment`. |

## Build the companion

```bash
# Run in a Bash terminal.
export OVLIVE_DIR="$HOME/ovlive-v0.2.0"
git clone --depth 1 --branch v0.2.0 https://github.com/NVIDIA-Omniverse/ovlive.git "$OVLIVE_DIR"
git -C "$OVLIVE_DIR" rev-parse HEAD
```

Expect `45670cc059d58170dab5d5025b94a999017dc513`. Stop if the checkout already existed or the revision differs. Use this checkout for both images and the chart.

```bash
# Run in a Bash terminal.
export LIVE_TAG=$(git -C "$OVLIVE_DIR" rev-parse --short=12 HEAD)
export SERVICE_IMAGE="$IMAGE_PREFIX/live-edit-service:$LIVE_TAG"
export CONFORMANCE_IMAGE="$IMAGE_PREFIX/live-edit-conformance:$LIVE_TAG"
TAG="$LIVE_TAG" bash "$IMAGES" build live-edit-service
docker buildx build --load -f "$OVLIVE_DIR/service/Dockerfile.conformance" \
  -t "$CONFORMANCE_IMAGE" "$OVLIVE_DIR/service"
docker image inspect --format '{{.Id}} {{.Architecture}}' "$SERVICE_IMAGE" "$CONFORMANCE_IMAGE"
```

Expect two distinct image IDs. If the Docker build fails because it cannot read the `$OVLIVE_DIR/service` build context, check [build failures](troubleshooting.md#build-and-load-images). Keep `TAG` at the workspace revision outside the companion commands. If you came from the kind lab, continue with the [optional developer checks](#optional-developer-checks) in your lab shell. Otherwise, continue with [Configure protected access](#configure-protected-access).

## Configure protected access

Complete [Ingress Access](ingress.md) and the [Storage access test](integration-tests.md#compare-two-identities). Use the shared cluster's private `VALUES` directory. Provision a dedicated Valkey instance with persistent storage, backups, `appendonly yes` and `maxmemory-policy noeviction`. Create Secret `live-edit-env` with key `valkey-url` through your secret manager. Verify encryption and credentials with the Valkey administrator.

| Secret `live-edit-env` key | Type | Required | Meaning |
| --- | --- | --- | --- |
| `valkey-url` | URL string | Yes, unless `valkey.url` is set in values | Valkey connection URL, with any embedded credentials URL-encoded. |

Check that the Secret exists with `kubectl -n storage-apis get secret live-edit-env`. If the pod later reports readiness `NOT_SERVING`, check Valkey connectivity, credentials and TLS first.

Edit [live-edit.yaml](values/live-edit.yaml) in `$VALUES`. Confirm that Storage enforces the caller's token on `HEAD /v1alpha/fileobject/by-address/{encoded-address}`. **Anyone who can read the base asset can modify its live sessions.** The [ovlive v0.2.0 authorization check](https://github.com/NVIDIA-Omniverse/ovlive/blob/45670cc059d58170dab5d5025b94a999017dc513/service/docs/service/docs/authentication.md#request-authorization) uses read access for both viewing and editing. Restrict base-layer reads to trusted collaborators. Grant write access separately to clients that save changes back to Storage.

| Field | Type | Required here | Value and purpose |
| --- | --- | --- | --- |
| `authorization.enabled` | Boolean | Yes | `true` checks access to the base layer. |
| `authorization.protocol` | String | Yes | `rest` checks access with `HEAD` by address. `grpc` calls Storage gRPC `FileObjectService.Stat` instead and also switches User Info calls to gRPC; then `storageServiceEndpoint` must be the Storage gRPC endpoint. |
| `authorization.storageServiceEndpoint` | URL string | Yes | Protected HTTPS Storage base URL reachable from the pod. |
| `checkpoint.enabled` | Boolean | Yes | `false` selects AOF-only recovery here. To enable checkpoints, configure a real checkpoint adapter. |
| `envSecretName` | String | Yes | Secret containing the Valkey connection URL. |
| `httpProxy.fqdn` | Object | Yes | Set string `host` and `domain` for a trusted HTTP/2 endpoint. Match the TLS Secret and auth extension. |

## Install the shared release

In the shared deployment shell, complete the [registry handoff](build.md#move-images-to-a-shared-cluster). Keep the approved registry in `IMAGE_PREFIX`. Restore the companion settings below from the same build host. Adjust the clone location and local image prefix if you changed them. Check the two image IDs against your build record before pushing.

```bash
# Run in a Bash terminal.
export OVLIVE_DIR="$HOME/ovlive-v0.2.0"
export LIVE_TAG=45670cc059d5
export SERVICE_IMAGE="workspace-local/live-edit-service:$LIVE_TAG"
export CONFORMANCE_IMAGE="workspace-local/live-edit-conformance:$LIVE_TAG"
docker image inspect --format '{{.Id}} {{.Architecture}}' "$SERVICE_IMAGE" "$CONFORMANCE_IMAGE"
```

With the expected IDs and the approved destination confirmed, push only the service image. Stop on any error. If the push is refused, check registry sign-in for `IMAGE_PREFIX` in the [registry handoff](build.md#move-images-to-a-shared-cluster).

```bash
# Run in a Bash terminal.
(
  set -eu
  docker tag "$SERVICE_IMAGE" "${IMAGE_PREFIX:?}/live-edit-service:$LIVE_TAG"
  TAG="$LIVE_TAG" bash "$IMAGES" values live-edit-service
  TAG="$LIVE_TAG" bash "$IMAGES" push live-edit-service
)
```

Verify the registry digest and cluster pull access before installing the chart.

```bash
# Run in a Bash terminal.
helm upgrade --install live-edit-service "$OVLIVE_DIR/service/helm/live-edit-service" \
  -n storage-apis -f "$VALUES/live-edit.yaml" -f "$VALUES/images/live-edit.yaml" --wait
kubectl -n storage-apis rollout status deployment/live-edit-service
```

Expect a successful rollout and the external [Discovery catalog](discovery.md#check-both-catalogs) to list `nvidia.omniverse.live.v1alpha.LiveService` at a client-reachable gRPC URL. For `startup refused by durability guard`, check AOF and the checkpoint adapter. The pinned chart enables checkpoints by default with a disabled adapter. For `405` on access checks, correct the Storage route. Keep authorization enabled.

## Verify a real session

Start only after the rollout in [Install the shared release](#install-the-shared-release) succeeded and the external catalog lists the Live Service. Set `LIVE_URL` to the external HTTPS gRPC URL and `BASE_LAYER` to an existing writable disposable USD address. Use an absolute private `LIVE_TOKEN_FILE` path containing the raw access token or JSON with `access_token`. The container user (UID 65532) must be able to read that mount. Use a narrowly scoped file ACL or secret mount.

```bash
# Run in a Bash terminal.
docker run --rm \
  -e CONFORMANCE_GRPC_ENDPOINT="${LIVE_URL:?Set LIVE_URL}" \
  -e CONFORMANCE_BASE_PATH="${BASE_LAYER:?Set BASE_LAYER}" \
  -e CONFORMANCE_AUTH_TOKEN_FILE=/auth/token \
  -v "${LIVE_TOKEN_FILE:?Set LIVE_TOKEN_FILE}:/auth/token:ro" \
  "$CONFORMANCE_IMAGE" --profile deployment
```

| Container variable | Type | Required | Meaning |
| --- | --- | --- | --- |
| `CONFORMANCE_GRPC_ENDPOINT` | URL string | Yes | Live Edit gRPC URL. Here the external HTTPS URL; in the kind lab `http://live-edit-service:50001`. |
| `CONFORMANCE_BASE_PATH` | Resource URI | Yes | Existing writable USD address used as the base layer. |
| `CONFORMANCE_AUTH_TOKEN_FILE` | File path in the container | Yes | File with the raw access token or JSON with `access_token`. |

Require exit zero. For `Unauthenticated`, check token expiry and audience. For `PermissionDenied`, check the exact base path and policy. The companion's [conformance test README](https://github.com/NVIDIA-Omniverse/ovlive/blob/v0.2.0/service/conformance_tests/README.md) describes the additional permissions and multi-replica profiles.

1. Open the base layer in two authorized clients. Expect the same layer content in both.
2. Join the same named session from both clients. Expect each client to show the session as joined.
3. Change a property in the first client. Confirm the second sees it without reopening.
4. Attempt to join with an ungranted identity. Require a denial.

Record each outcome separately. See the [Live Edit deployment reference](../../../skills/usd-content-workspace-expert/references/deploy-live-edit.md) for identity and discovery alternatives.

## Optional developer checks

Use a separate shell for the [optional kind lab](lab.md#test-collaborative-editing). Run these checks only with the local images, disposable data and lab kubeconfig. The Compose suite requires Docker Compose v2.

### Test the service locally

On a private machine, use the [test override](live-test.yaml) with the companion's Compose file. The override sets `services.conformance.environment.CONFORMANCE_AUTH_TOKEN_FILE` to `/fixture.jwt`, mounts the file named by `LIVE_FIXTURE` there read-only, and sets `networks.default.internal: true` so the containers have no outside network. It mounts a disposable copy of the public unsigned test token and isolates the network. The container runs as UID 65532. A private checkout created with `umask 077` can otherwise prevent it from reading the file. Make only this public fixture readable inside its private temporary directory. Never copy a real token into this test. The fixture bypasses signature validation and disables resource authorization. Never reuse these settings or that identity on a shared deployment.

```bash
# Run in a Bash terminal.
(
  set -eu
  fixture_dir=$(mktemp -d "$HOME/ovlive-fixture.XXXXXXXX")
  export LIVE_FIXTURE="$fixture_dir/fixture.jwt"
  trap 'rm -f "$LIVE_FIXTURE"; rmdir "$fixture_dir"' EXIT
  install -m 0644 "$OVLIVE_DIR/service/conformance_tests/local-test-token.jwt" "$LIVE_FIXTURE"
  compose=(docker compose -p "ucw-live-$$" \
    -f "$OVLIVE_DIR/service/conformance_tests/docker-compose.yml" \
    -f docs/getting_started/full/live-test.yaml)
  trap '"${compose[@]}" down --volumes; rm -f "$LIVE_FIXTURE"; rmdir "$fixture_dir"' EXIT
  "${compose[@]}" up --exit-code-from conformance --abort-on-container-exit
)
```

Expect the conformance container to exit zero with no failed cases. The pinned suite runs core and deployment cases. For `CONFORMANCE_AUTH_TOKEN_FILE could not be read as text`, verify that the public fixture exists in the pinned checkout and Docker can mount the temporary directory. Keep the original file permissions intact. The trap removes this test project's temporary volumes.

### Check the Kubernetes chart locally

Before [finishing the kind lab](lab.md#finish-the-lab), run the [local installer](lab/live.sh) once in the lab shell. It loads your image, creates a disposable [Valkey pod](lab/valkey.yaml), installs a single replica without ingress and checks gRPC reflection and anonymous denial on a random loopback port.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/lab/live.sh
```

Expect `PASS Live Edit v1alpha: anonymous ListSessions rejected`. If the command reports `AlreadyExists`, inspect the prior resources instead of overwriting credentials. The temporary Valkey data disappears with the pod. This test does not exercise a signed-in client.

### Exercise sessions on a stored layer

Keep the lab running. Copy the full `.usda` address printed after `PASS Storage v1beta` by the [lab verification](lab.md#verify-the-data). Use that address for the [in-cluster session test](lab/session.sh). The test uses the public unsigned identity from ovlive. The lab Storage endpoint checks that the base layer exists but does not validate identities. Never run this fixture against a shared environment.

```bash
# Run in a Bash terminal.
read -r -p 'Lab Storage address: ' BASE_LAYER
export BASE_LAYER
bash docs/getting_started/full/lab/session.sh
```

Allow up to six minutes. Expect the deployment suite to pass and a final `PASS Live Edit v1alpha` with your address. The client creates and deletes sessions, writes layers, checks streamed updates and reconnects, and tests peer presence. For `Expected a .usda address from the lab verifier`, or a base layer that no longer exists, run the lab verification again and use the new address. For `Check pod lab-session-<id> (Failed)`, inspect that pod's logs and events in the `ucw-lab` namespace. The test pod and fixture stay there until [lab cleanup](lab.md#finish-the-lab).

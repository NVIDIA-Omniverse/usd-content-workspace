<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Test the core on kind (optional)

**kind** stands for **Kubernetes IN Docker**. It runs Kubernetes nodes as Docker containers. You can create a temporary cluster on your Linux build host and delete it when you finish. You do not need a separate VM, a cloud account or a running MicroK8s cluster.

Use this lab to check that **Auto Discovery** lists the reference **Storage Service**, that a USD file downloads byte for byte as you saved it, and that **Metadata** returns `review=ready`. The lab uses its own images, storage and cluster configuration. It leaves the MicroK8s filesystem adapter and its files untouched. If you only need the adapter, [wrap up the developer deployment](../developer/wrapping-up.md).

**Moto** emulates S3 in memory and **PostgreSQL** stores metadata. Both lose their data when their pods are replaced. The core test runs without external ingress or cloud credentials. It leaves real S3 authorization untested. The optional [Navigator test](#test-storage-navigator-on-kind) reads a public S3 bucket.

| Term | Meaning on This Page |
| --- | --- |
| grpcurl | Command-line gRPC client; the scripts use it to call Metadata, health and User Info over gRPC. |
| NetworkPolicy | Kubernetes resource that restricts pod traffic. Some kind network plugins do not enforce it. |
| User Info Service | `microsoft-graph-userinfo-service`; answers user and group lookups. See [User Info Service](userinfo.md). |
| Event Aggregation, Event Consumer | Notification Services that publish events to RabbitMQ and stream them to subscribers. See [Notification Services](notifications.md). |
| RabbitMQ | Message broker of the Notification Services. The lab runs one broker pod, `lab-broker`. |
| AMQP | Protocol the Notification Services use to talk to RabbitMQ; the lab URI has the form `amqp://lab:<password>@lab-broker.ucw-lab.svc.cluster.local:5672`. |
| MicroK8s | Single-node Kubernetes distribution used by the [developer deployment](../developer/deploy-storage.md). |
| USD | Universal Scene Description, the scene format of the files this lab writes and reads. |
| uv | Python project runner; [verify.sh](lab/verify.sh) uses it to run the Discovery catalog conformance check. |
| Envoy auth extension | Service that validates access tokens for Envoy before a protected request is forwarded. See [Authentication](authentication.md). |
| Cedar | Policy language of the Permission Service. See [Permissions Service](permissions.md). |
| Permission UI | Browser application for administering Permission Service policies. See [Storage Navigator and Permission UI](navigator.md). |
| Server-sent events (SSE) | HTTP response that stays open and sends `event:` and `data:` lines as events occur. |
| Valkey | Open-source key-value store through which Live Edit coordinates edits. |
| Archive, USD Search | Optional Navigator features (`config.features.archiveService`, `config.features.usdSearch`); this lab turns both off. |

## Before you begin

Open a separate Bash terminal at the repository root. [Prepare the build host](build.md#prepare-the-build-host) and [build the two core images](build.md#build-the-first-pair), then return here. Keep `IMAGE_PREFIX`, `TAG` and `IMAGES` in that shell. Use Docker, kind (tested with v0.30.0), kubectl, Helm 3 with `--set-json` support, Bash, Python 3, uv, jq, curl, grpcurl and cmp. Allow access to public registries and Python packages. Use a private host. The lab has no application authentication and some network plugins ignore NetworkPolicy.

```bash
# Run in a Bash terminal.
kind get clusters
docker info --format '{{.Architecture}}'
bash "$IMAGES" inspect storage-service auto-discovery-service
```

Expect two AMD64 image IDs and no existing `ucw-lab`. If that name already exists, stop and choose a different Docker host. Never reuse an unknown cluster.

## Run the test with an agent

**Prompt**

```text
Read AGENTS.md and docs/getting_started/full/lab.md. Check the Docker host,
free space, image IDs and existing kind clusters. Stop if ucw-lab exists.
Create ucw-lab with its own kubeconfig. Run the Moto test through Verify
the data. Report the revision, Discovery entry, file comparison, metadata
value and any failed or skipped checks. Leave the lab available for review.
Do not change MicroK8s, push images or use cloud credentials.
```

A successful report states the repository revision, a Discovery catalog entry for `storage-service`, `PASS Storage v1beta` with the object address (the `cmp` comparison passed), `PASS Metadata v1beta: review=ready`, and no failed or skipped checks.

## Create the cluster

From the repository root, create an isolated kubeconfig. The private temporary directory must be visible to Docker for image loading.

```bash
# Run in a Bash terminal.
umask 077
export LAB=$(mktemp -d "$HOME/workspace-lab.XXXXXXXX")
export KUBECONFIG="${LAB:?}/config"
export TMPDIR="$LAB"
kind create cluster --name ucw-lab --kubeconfig "$KUBECONFIG" --wait 180s
kubectl --context kind-ucw-lab get nodes
```

Expect one Ready control-plane node. If `kubectl` prints `No resources found` or the node is `NotReady`, check the Docker context and [cluster access](troubleshooting.md#connect-to-kubernetes). Keep the same shell for the entire lab.

Continue with [Start the backing services](#start-the-backing-services) to test with Moto, or [test Storage Navigator on kind](#test-storage-navigator-on-kind) using a public S3 bucket.

## Start the backing services

Before you begin this section, `kubectl --context kind-ucw-lab get nodes` must show one Ready node from [Create the cluster](#create-the-cluster).

Run [prepare.py](lab/prepare.py) once. It creates a new namespace, generates temporary credentials and applies [the backend resources](lab/backends.yaml). The job sends an unsigned request to create the `scenes` bucket.

```bash
# Run in a Bash terminal.
python3 docs/getting_started/full/lab/prepare.py
kubectl --context kind-ucw-lab -n ucw-lab get pods,jobs
```

Expect `lab-mock` and `lab-store` to show `1/1` ready and `init-mock-bucket` to complete. For `AlreadyExists`, inspect the namespace before doing anything else. For a job timeout (`error: timed out waiting for the condition on jobs/init-mock-bucket`), inspect `kubectl --context kind-ucw-lab -n ucw-lab logs job/init-mock-bucket`. Check DNS for `lab-mock.ucw-lab.svc.cluster.local` and the S3 readiness probe.

## Load the images

Before you begin this section, the `ucw-lab` cluster must exist and `bash "$IMAGES" inspect` must have shown both image IDs in [Before you begin](#before-you-begin).

```bash
# Run in a Bash terminal.
bash "$IMAGES" load storage-service auto-discovery-service
```

Expect both images to load or already be present. For `no such file or directory`, check that Docker can read `TMPDIR`. See [image troubleshooting](troubleshooting.md#build-and-load-images).

## Deploy Storage

Before you begin this section, the backing services must be ready ([Start the backing services](#start-the-backing-services)) and both images loaded ([Load the images](#load-the-images)).

The [lab values](lab/storage.yaml) use path-style S3 addressing and the PostgreSQL instance in the same namespace. The chart runs a bootstrap container before the service.

| Field in `lab/storage.yaml` | Type | Required | Lab Value and Meaning |
| --- | --- | --- | --- |
| `config.storage.s3.endpoints.<address>` | Object | Yes | Key `http://lab-mock.ucw-lab.svc.cluster.local/scenes`: the canonical address of the Moto bucket. |
| `.bucket`, `.region`, `.endpointUrl` | Strings | Yes | `scenes`, `us-east-1`, and the Moto service URL. |
| `.addressingStyle` | String | No | `path`: the bucket name is in the URL path. |
| `.credentials.accessKey.accessKeyId`, `.secretAccessKey` | Strings | Yes | `${LAB_ACCESS_ID}` and `${LAB_SECRET_KEY}` from Secret `lab-client`. |
| `.metadataBackend` | String | No | `local`: binds the bucket to the `config.metadata.local` backend. |
| `config.metadata.local.postgres.host`, `.dbname` | Strings | Yes | `lab-store.ucw-lab.svc.cluster.local` and `postgres`. |
| `config.metadata.local.postgres.credentials.password.user`, `.password` | Strings | Yes | `postgres` and `${LAB_DB_PASSWORD}` from `lab-client`. |

```bash
# Run in a Bash terminal.
helm upgrade --install storage-service storage/reference/storage-service/helm \
  --kube-context kind-ucw-lab -n ucw-lab -f docs/getting_started/full/lab/storage.yaml \
  --set-string image.repository="$IMAGE_PREFIX/storage-service",image.tag="$TAG" --wait
```

Expect `STATUS: deployed`. If the pod stays in initialization (`kubectl get pods` shows `Init:0/1`), inspect the `storage-service-bootstrap` container logs privately. Check database readiness and the Secret names.

## Deploy Auto Discovery

Before you begin this section, [Deploy Storage](#deploy-storage) must report `STATUS: deployed`.

```bash
# Run in a Bash terminal.
helm upgrade --install auto-discovery-service \
  discovery/reference/discovery-service/operator/helm/auto-discovery-service \
  --kube-context kind-ucw-lab -n ucw-lab \
  --set-string image.repository="$IMAGE_PREFIX/auto-discovery-service",image.tag="$TAG" \
  --set image.pullPolicy=Never --set-json 'image.pullSecrets=[]' --wait
```

Expect `STATUS: deployed`. For `ErrImageNeverPull`, compare the loaded and requested tags. Do not switch to an unrelated registry image.

## Verify the data

Before you begin this section, [Deploy Storage](#deploy-storage) and [Deploy Auto Discovery](#deploy-auto-discovery) must both report `STATUS: deployed`. Run the [verification script](lab/verify.sh) from the repository root. It uses randomly assigned loopback ports and closes its own forwards. Each run writes a new small USD file and a metadata value.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/lab/verify.sh
```

Require a zero exit code, a passing Discovery catalog check, `PASS Storage v1beta` with the object address and `PASS Metadata v1beta: review=ready`. An HTTP response alone cannot prove the bytes match. The script compares them with `cmp` and checks the individual gRPC batch result.

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `schema-version` | Integer | Yes | `2` for the Auto Discovery catalog on `/api/v2beta/services` (also served at the compatibility alias `/api/v2/services`) |
| `data_object_size` | Integer | Yes | Byte count of the exact request body |
| `resourceLocation.resourceAddress` | URI string | Yes | Unencoded address of the newly written object |
| `userMetadataKey`, `userMetadata` | String, JSON value | For this update | Key `review` and string value `ready` |

For `Missing Storage fileobject endpoint` (the catalog lacks Storage), check [Discovery registration](discovery.md#register-services). For a file error (a `curl: (22)` HTTP error, or `cmp` reporting that the files differ), check the bucket job and [Storage configuration](storage.md#configure-the-backend). For a batch error (the script prints the gRPC batch response, a JSON object with a `results` array, and exits 1), inspect the entry and check that `metadataBackend` selects the configured database. The [Metadata guide](../metadata.md) explains which API version the check covers.

The core test ends here. [Finish the lab](#finish-the-lab) or continue with the optional checks, starting at [Check the Envoy auth extension](#check-the-envoy-auth-extension). [Build the additional images](build.md#build-the-rest-of-the-workspace) for the checks you choose. For notification conformance, [test the images locally](notifications.md#test-the-images-locally) before checking delivery.

## Check the Envoy auth extension

Build `envoy-auth-extension` using [the image helper](build.md#build-the-rest-of-the-workspace). Run the [health check](lab/auth.sh) in the same lab shell. It mounts a temporary configuration with authentication disabled and checks the named authorization service on a random Docker loopback port.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/lab/auth.sh
```

Expect `PASS Envoy auth extension: SERVING`. For `No SERVING response`, check that Docker can read the lab directory and that grpcurl can load the [health contract](../../../permissions/reference/envoy-auth-extension/tools/health.proto). The container stops on exit. Test token validation through [authenticated ingress](ingress.md) separately.

## Test directory lookups

Before discarding the lab, build `microsoft-graph-userinfo-service` with the [image helper](build.md#build-the-rest-of-the-workspace). Use the lab shell with the core checks passing. Run [the local User Info Service check](lab/directory.sh) once.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/lab/directory.sh
```

The [directory settings](lab/userinfo.yaml) disable the sync writer and permission checks. The User Info Service combines static records with an empty PostgreSQL cache in a separate `lab_directory` database. Keep user, group and membership caching enabled. Without the cache, listing users can call Microsoft Graph even when an individual lookup succeeds.

| Field in `lab/userinfo.yaml` | Type | Required | Lab value and meaning |
| --- | --- | --- | --- |
| `writer.enabled` | Boolean | Yes | `false`: no writer pod synchronizes Microsoft Graph into PostgreSQL. |
| `reader.enabled`, `reader.replicaCount` | Boolean, integer | Yes | `true` and `1`: one reader pod serves the REST and gRPC read APIs. |
| `providers.cache.enabled` | Boolean | Yes | `true`: reads use the local cache instead of calling the provider for every request. |
| `providers.cache.users.enabled`, `.groups.enabled`, `.memberships.enabled` | Booleans | Yes | `true`: when `false`, that kind of query goes directly to Microsoft Graph. |
| `providers.cache.postgres.host`, `.dbname` | Strings | Yes | `lab-store.ucw-lab.svc.cluster.local` and `lab_directory`. |
| `providers.cache.postgres.password.secretRef` | Object | Yes | Secret `lab-client`, key `LAB_DB_PASSWORD`. |
| `permission.enabled` | Boolean | Yes | `false`: API calls are not authorized against the Permission Service. |
| `staticDirectory.enabled` | Boolean | Yes | `true`: mounts the static users, groups and memberships into the reader. |
| `staticDirectory.users[]` | Array of objects | Yes | `lab-user`; each entry needs `id`, `display_name` and `username`. |
| `staticDirectory.groups[]`, `staticDirectory.memberships[]` | Arrays of objects | Yes | Group `lab-group` with member `lab-user`. |

Source: the [User Info chart values](../../../user-identity/reference/microsoft-graph-userinfo-service/helm/microsoft-graph-userinfo-service/values.yaml).

Expect `PASS User Info v1beta: static user and group`. For `404`, check the seeded IDs and the static directory mount. For `database "lab_directory" already exists`, check the previous setup before retrying. The setup creates the database once using `kubectl exec` in the lab's PostgreSQL pod.

After the User Info Service is ready, complete the [native client prerequisites](../user-identity.md#before-you-begin) and run the REST and gRPC suites. This command reuses the existing User Info Service.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/lab/directory.sh --conformance
```

Expect 34 passing checks with this snapshot, including membership, filters and unknown IDs. If `Fixture sampling` fails, check the User Info Service's cache settings, database and seeded membership. Stop if an error references Graph. Use [User Info](userinfo.md) for actual Graph synchronization and authorization.

## Check a local permission policy

Build `permission-service` and complete the [native client prerequisites](../permissions.md#before-you-begin). From the repository root in the build shell, run the [policy check](lab/permissions.sh). It starts a separate Docker container on random loopback ports and stops it on exit.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/lab/permissions.sh
```

Require the REST and gRPC checks to pass. The [lab grant](lab/policies.yaml) allows one principal to read a specific test resource. If that read fails, compare the action, principal and resource with the grant:

| Grant Part | Type | Required | Lab Value |
| --- | --- | --- | --- |
| `principal` | Cedar entity | Yes | `Principal::"conformance-test-principal"` |
| `action` | Cedar entity | Yes | `Action::"conformance-test:read"` (service `conformance-test`, action `read` in [lab/metadata.yaml](lab/metadata.yaml)) |
| `resource` | Cedar entity | Yes | `ConformanceTestResource::"conformance-test-resource"` |

This test disables token validation. Verify [Storage enforcement](permissions.md#enable-storage-enforcement) separately with real identities.

## Generate a preview through RabbitMQ

Build both event images and both thumbnail images as described in [Build the rest of the workspace](build.md#build-the-rest-of-the-workspace). Keep this private lab isolated. It has a single ephemeral broker, no external routes and no authentication on event requests. The [thumbnail fixture](lab/thumbnails.yaml) supplies an inert token for the lab only. Never use this configuration with real content.

Before you begin this section, [Verify the data](#verify-the-data) must pass. Install the [event and thumbnail releases](lab/events.sh) once.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/lab/events.sh
```

Require a ready `lab-broker` and a successful task worker rollout. If a release stalls (Helm stops after `--timeout 4m` with `INSTALLATION FAILED`), inspect `kubectl --context kind-ucw-lab -n ucw-lab get pods,events`. For `AlreadyExists`, inspect the earlier attempt. These setup scripts refuse to replace existing fixtures. Recreate only your own disposable lab for a clean retry.

### Verify delivery and filtering

Run the [notification test](lab/delivery.sh) after installing the Notification Services. It opens a server-sent event stream for a unique test prefix and publishes two synthetic events through Event Aggregation.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/lab/delivery.sh
```

Expect `PASS Notifications`. The consumer must deliver the matching address and exclude the unrelated address during the test window. For `No stream match`, check that both services use the same RabbitMQ virtual host. For `Unexpected delivery`, check the filter against the [consumer contract](../../../notifications/reference/event-consumer-service/docs/consuming-events.md).

| Field | Type | Required here | Value |
| --- | --- | --- | --- |
| `event_type` | String | Yes | `omni.storage.created` |
| `filters[].filter_type` | String | Yes | `starts_with_greedy` matches the folder prefix. |
| `resource.resource_id` | URI string | Yes | Address under the test folder or the unrelated control folder. |
| `message` | Object | Yes | Nonempty test payload with a `test` string holding the address. |
| `occurred_at` | Timestamp string | Yes | UTC event time in RFC 3339 format. |

### Check the generated file

Before you begin this section, `events.sh` must have completed ([Generate a preview through RabbitMQ](#generate-a-preview-through-rabbitmq)). Request a preview through the [verification script](lab/preview.sh). The request uses the PNG bundled with Navigator.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/lab/preview.sh
```

Expect `PASS Thumbnail`, the output dimensions and a nonzero byte count. The script uploads a new source through Storage, submits a generation request, polls for its association and downloads the resulting PNG. This tests the broker and conversion worker. An S3 provider change feed requires [separate validation](notifications.md#verify-delivery).

If the script reports `No lab preview`, check the worker queue and its Storage connection. To run the REST and gRPC suite as well, complete the [native build prerequisites](../thumbnails.md#before-you-begin) and run `bash docs/getting_started/full/lab/preview.sh --conformance`. Expect `[PASS]` for every case and exit status 0. The suite writes additional disposable objects. If a case fails, first rerun `preview.sh` without `--conformance` and require `PASS Thumbnail`, then use [Recover and Integrate](../thumbnails.md#recover-and-integrate) in the Thumbnails API guide.

## Check the browser applications

Build `storage-navigator` and `permission-ui` using [the frontend build contexts](build.md#build-the-rest-of-the-workspace). Run the [browser asset check](lab/clients.sh) once. It installs both charts without ingress and reads their entry pages over temporary loopback forwards.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/lab/clients.sh
```

Expect `PASS storage-navigator` and `PASS permission-ui`, each with a title and a nonempty JavaScript asset. For `Missing` followed by the application name and `entry script`, check the index page and the image tag. The example domains are placeholders. Complete [browser sign-in and file transfer](navigator.md) on the protected installation.

(browse-a-public-s3-bucket-from-a-vm)=
## Test Storage Navigator on kind

Use **Storage Navigator** to browse a public S3 bucket, download a USD file and verify its contents. This optional test deploys **Navigator**, **Auto Discovery** and **Storage** together. The cluster needs outbound access to S3 in `us-west-2`. You don't need AWS keys or a sign-in.

After [creating the cluster](#create-the-cluster), run these commands from the repository root in the same shell. Use the two core images from [Before you begin](#before-you-begin).

1. If `bash "$IMAGES" inspect storage-navigator` fails instead of printing an image ID and architecture, build Navigator. Otherwise skip this step.

   ```bash
   # Bash in the lab shell.
   bash "$IMAGES" build storage-navigator
   ```

   Expect exit status 0. For build failures, see [Build and load images](troubleshooting.md#build-and-load-images).

2. Run the installer:

   ```bash
   # Bash in the lab shell.
   bash docs/getting_started/full/lab/navigator.sh
   ```

   The [installer](lab/navigator.sh) creates a separate `ucw-browser` namespace. It configures [anonymous read-only S3 access](lab/public-s3.yaml) and serves [Navigator](lab/navigator.yaml), Discovery and Storage through [one NGINX listener](lab/navigator-nginx.conf). Expect three Ready pods and `Forwarding from 127.0.0.1:29361 -> 8080`. Leave this terminal open.

| If the installer stops with | Fix |
| --- | --- |
| `Expected the dedicated kind-ucw-lab kubeconfig` | Return to the shell from [Create the cluster](#create-the-cluster), where `KUBECONFIG` is `$LAB/config`. |
| `AlreadyExists` for namespace `ucw-browser` | The installer already ran in this cluster. Restart only the port forward, as in [Check the browser connection](#check-the-browser-connection). |
| `INSTALLATION FAILED` from Helm after `--timeout 3m` | Inspect `kubectl --context kind-ucw-lab -n ucw-browser get pods,events`. |

````{note}
If `kubectl port-forward` runs in a VM and your browser runs on your workstation, forward the same port over SSH. Replace `user@vm` with your SSH destination and leave the tunnel open while browsing. The Kubernetes configuration stays the same.

```bash
# Bash or zsh on the workstation.
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:29361:127.0.0.1:29361 user@vm
```

The command prints nothing while the tunnel is open. If it exits immediately, port 29361 is already in use on the workstation or the SSH login failed; stop the other listener or fix the SSH destination, then retry.
````

Open [Navigator](http://127.0.0.1:29361) in desktop Chrome or Edge. Use the exact address advertised by Discovery, `http://127.0.0.1:29361`. Keep the unauthenticated listener on loopback.

If a numbered step in this section does not show the expected result, use [Check the browser connection](#check-the-browser-connection).

1. Double-click **omniverse-content-production.s3.us-west-2.amazonaws.com**. Expect the **Samples** folder. An empty tree is covered in [Check the browser connection](#check-the-browser-connection).
2. Double-click **Samples**. Expect the **Robot-OVRTX** folder.
3. Double-click **Robot-OVRTX**. Expect `backdrop.usd` and `robot-ovrtx.usda`.
4. Reload the page. Expect both files to remain visible.
5. Select `robot-ovrtx.usda`. Expect the file to be highlighted.
6. Open **Versions**. Expect a version list. For `412`, see [Check the browser connection](#check-the-browser-connection).
7. Right-click `robot-ovrtx.usda` and choose **Download**. Expect a folder picker. If no picker opens, see the **No save dialog** entry in [Check the browser connection](#check-the-browser-connection).
8. Select an empty local folder in the picker.
9. If the browser asks for permission to save to that folder, allow it; otherwise continue. Expect `robot-ovrtx.usda` in that folder.
10. From that folder, compare the saved file with a separate read through Storage. The public sample may change over time.

```bash
# Bash or zsh on the workstation, in the download folder.
base=http://127.0.0.1:29361
key='https%3A%2F%2Fomniverse-content-production.s3.us-west-2.amazonaws.com%2FSamples%2FRobot-OVRTX%2Frobot-ovrtx.usda'
curl -fsS "$base/v1alpha/fileobject/by-address/$key" | cmp - robot-ovrtx.usda
```

Expect no output and exit status zero. This checks the downloaded bytes. It does not exercise writes or authenticated access. If `cmp` prints `- robot-ovrtx.usda differ: byte <n>, line <n>`, repeat steps 7 to 9 and rerun the comparison. The public sample can change between the two reads. If `curl` prints `curl: (22) The requested URL returned error:` followed by a status, check the encoded key and the port forward.

### Check the browser connection

- `No active connection.` — Open [config.json](http://127.0.0.1:29361/config.json). Expect `defaultDiscovery` to equal `http://127.0.0.1:29361`. A sample domain means you opened the [asset check](#check-the-browser-applications) or used the shared example values.
- Empty tree — Open the [external catalog](http://127.0.0.1:29361/api/v2/services) (the compatibility alias of `/api/v2beta/services`). Expect `storage-service` with the same REST URL and `filefolder` at `/v1alpha`. The internal catalog advertises cluster DNS names. Check the [bucket list](http://127.0.0.1:29361/v1alpha/capabilities/top-level-addresses) next.
- **Versions** returns `412` — Check for a `versioningEnabled: false` override. It disables enumeration in Storage even if S3 allows listing versions. Keep intentional restrictions on your own backend.
- **No save dialog** — Use a desktop browser with a native folder picker. This lab disables Archive and USD Search. A headless browser download event alone cannot validate the save.

| Field | Type | Required | Where | Expected Value |
| --- | --- | --- | --- | --- |
| `defaultDiscovery` | String URL | Yes | Navigator `config.json` (from `config.defaultDiscovery` in [navigator.yaml](lab/navigator.yaml)) | `http://127.0.0.1:29361` |
| `services[].name` | String | Yes | External catalog | `storage-service` |
| `services[].rest.url` | String URL | Yes | External catalog | The same REST URL Navigator uses |
| `services[].rest.endpoints[].name`, `.versions` | String, object | Yes | External catalog | Includes `filefolder` with a `v1alpha` path |
| `config.storage.s3.endpoints.<address>.versioningEnabled` | Boolean | No, default `true` | Storage values | Omitted in [public-s3.yaml](lab/public-s3.yaml); `false` disables version listing |

To reconnect after stopping the port forward, run this command with the same kubeconfig. The installer expects a new namespace, so you only need to restart the forward. Expect `Forwarding from 127.0.0.1:29361 -> 8080`. If the command exits instead, another process holds port 29361 or the `ucw-browser` namespace is gone; stop the other forward, or rerun the installer only in a new cluster.

```bash
# Bash in the lab shell.
kubectl --context kind-ucw-lab -n ucw-browser port-forward --address 127.0.0.1 service/storage-navigator 29361:8080
```

Stop port forwarding with Ctrl+C. Continue with [the local backing services](#start-the-backing-services) or [finish the lab](#finish-the-lab).

## Test collaborative editing

Follow the [Live Edit source build](live-edit.md#build-the-companion), [Compose suite](live-edit.md#test-the-service-locally) and [Kubernetes check](live-edit.md#check-the-kubernetes-chart-locally) in the same shell. Verify that anonymous session listing fails. Then [run the session suite on the stored USD layer](live-edit.md#exercise-sessions-on-a-stored-layer) before retiring the cluster. Use the [protected session test](live-edit.md#verify-a-real-session) with real identities.

## Inspect the lab fixtures

Use the scripts from the same clone. A downloaded helper can depend on other files in this tree. The lab's [port-forward helper](lab/forwards.sh) requires the dedicated kind context and binds only to loopback.

| Component | Input | Expected use |
| --- | --- | --- |
| Permissions | [Metadata](lab/metadata.yaml) and [policy](lab/policies.yaml) | A service name, action and resource type identify the one permitted read. |
| Messaging | [Broker setup](lab/queue.py) and [pod](lab/broker.yaml) | A lab username and generated password supplies the local AMQP URI. |
| Live Edit | [Valkey setup](lab/live.py) and [pod](lab/valkey.yaml) | The server uses a private URL and an ephemeral append-only log. |

The fixtures create these values. All are required by the services that read them.

| Fixture | Field | Type | Lab value |
| --- | --- | --- | --- |
| `metadata.yaml` | `services[].name`, `.actions` | String, array of strings | `conformance-test` and `[read]` |
| `metadata.yaml` | `services[].resourceTypes[].type`, `.evaluationPriority` | Strings | `ConformanceTestResource` and `permit` |
| `policies.yaml` | `policies[].policy` | String (Cedar) | The one `permit` statement in the [grant table](#check-a-local-permission-policy) |
| `queue.py` | Secret `lab-broker`, keys `RABBITMQ_DEFAULT_USER`, `RABBITMQ_DEFAULT_PASS` | Strings | `lab` and a generated password |
| `queue.py` | Secret `lab-events`, key `rabbitmq_uri` | AMQP URI string | `amqp://lab:<password>@lab-broker.ucw-lab.svc.cluster.local:5672` |
| `live.py` | Secret `live-edit-env`, key `valkey-url` | URI string | `redis://:<password>@lab-valkey.ucw-lab.svc.cluster.local:6379` |
| `live.py` | Secret `live-edit-env`, key `valkey.conf` | String | `requirepass`, `appendonly yes`, `maxmemory-policy noeviction` and `dir /data` |

## Finish the lab

Keep the cluster if you plan to repeat the test. To discard **all data in this disposable cluster**, first compare `kind get clusters` and `kubectl config current-context` with `ucw-lab` and `kind-ucw-lab` from [Create the cluster](#create-the-cluster). Run this only for the cluster you created in this terminal.

```bash
# Run in a Bash terminal.
if [[ -n "$LAB" && "$KUBECONFIG" == "$LAB/config" && $(kubectl config current-context) == kind-ucw-lab ]]; then
  kind delete cluster --name ucw-lab --kubeconfig "$KUBECONFIG"
fi
kind get clusters
```

Expect `ucw-lab` to be absent. If `kind get clusters` still prints `ucw-lab`, the guard did not match: `LAB` or `KUBECONFIG` changed, or the current context is not `kind-ucw-lab`. Return to the original lab shell and rerun the command. Close the lab shell. Return to your original terminal to [wrap up the MicroK8s deployment](../developer/wrapping-up.md).

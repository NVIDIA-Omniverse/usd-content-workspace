<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# USD Search (experimental)

**USD Search** reads assets through the **Storage Service** gRPC API, renders them and builds an index for text and image searches. In this example, you install USD Search 1.5.1, list a folder as the indexer and find a known asset through the private gateway. [Step 5](#step-5-index-changes-through-notifications-optional), [Step 6](#step-6-protect-the-gateway-with-ingress-optional) and [Step 7](#step-7-register-search-with-discovery-optional) independently add change notifications, authenticated access and Discovery registration.

```{warning}
**Everyone who can reach the search API can search the content its service identity can read.** With the Storage API backend, Search checks that results still exist but does not apply each caller's Storage permissions. Ingress authentication controls who can enter. Limit the indexer's grants to content shared by that entire audience. Use separate instances and identities for groups with different access.
```

The private installation is complete when the gateway returns the expected asset address. Notifications, ingress and Discovery registration are optional and can be enabled independently. Keep `global.omniverse_discovery.enabled` false until clients need the catalog entry.

USD Search is an experimental integration. Its source, chart and images come from the separate [usd-search](https://github.com/NVIDIA-Omniverse/usd-search) repository, not from this workspace's components; this page only connects USD Search 1.5.1 to the Storage API.

| Term | Meaning on This Page |
| --- | --- |
| Indexer | The USD Search components that list, read, render and index assets. Its crawler runs as deployments labeled `deepsearch.service.name=deepsearch-crawler`. |
| Service identity | The dedicated OpenID Connect principal the indexer uses to call Storage. |
| Thumbnail | Preview image returned with a search result. The `nucleus` thumbnail style reads sibling files in a `.thumbs` folder beside each asset. |
| Hybrid search | The gateway's `search_hybrid` endpoint. It accepts a text description (`hybrid_text_query`) or an exact file name (`file_name`). |
| API gateway | The `usdsearch-api-gateway` Service that answers search requests. |
| HTTPProxy | Contour route resource that exposes a service through ingress; see [Ingress Access](ingress.md). |
| Auth extension | The Envoy auth extension that validates user tokens on protected routes; see [Authentication](authentication.md). |
| Auto Discovery | The Discovery operator (`auto-discovery-service`) that builds the service catalog; see [Discovery](discovery.md). |
| RBAC | Kubernetes role-based access control: the Roles and RoleBindings that allow the chart's jobs and the Discovery operator to act in a namespace. |
| EULA | End-user license agreement: the USD Search chart and image terms. Setting `global.accept_eula=true` accepts them. |
| `oid` | Object ID claim in a Microsoft Entra ID access token. Storage policies name principals by it; see [Permissions](permissions.md#configure-identity-and-policies). |
| mTLS | Mutual TLS: both ends of a connection present certificates, as in a service mesh. |
| OpenSearch, Neo4j | Search engine and graph database that the USD Search chart deploys as dependency charts. A source build downloads them from their chart repositories. |

## Before you begin

- Verify [Storage](storage.md) and its [access policies](permissions.md#enable-storage-enforcement). Save a valid asset with a unique filename such as `search-probe.usda` in a dedicated test folder. Record the full folder and file addresses before the first crawl.
- Check the [1.5.1 support matrix](https://github.com/NVIDIA-Omniverse/usd-search/blob/566e4f075eb35960a42a4d1c5a8a5a4b4eddb5c2/docs/support-matrix.md). Plan for at least two GPUs (rendering and inference), 32 CPU cores and 128 GB RAM. Verify driver compatibility, GPU scheduling, RBAC for jobs and persistent volumes for the databases.
- Use Bash, Helm 3, kubectl, curl, jq and the [private test context and values directory](requirements.md#select-a-test-cluster). The stack runs in `storage-apis`. Install Search in its own `usdsearch` namespace in the same cluster. A separate cluster needs routable Storage endpoints and its own networking configuration.

**Prompt**

```text
Follow docs/getting_started/full/usd-search.md. Check the cluster, GPUs,
encrypted transport, approved audience and indexer permissions. Show
the chart version and rendered settings without displaying credentials.
Stop if the target or EULA approval is unclear. Test the private
installation first. Report Helm tests, folder listing, a text query and
the exact asset match separately. Run only the optional integrations
I selected. Distinguish gateway results from Navigator compatibility.
```

Confirm the context and available GPUs. Expect the approved context and at least two GPUs in total in the `nvidia.com/gpu` column. If `kubectl get namespace usdsearch` prints a namespace, confirm who owns it and review the existing release values before changing anything; if it belongs to another installation, stop and choose another cluster. If it prints nothing, create the namespace.

```bash
# Bash on the administration host.
kubectl config current-context
kubectl get nodes -o json | jq -r '.items[] | [.metadata.name, .status.allocatable["nvidia.com/gpu"]] | @tsv'
kubectl get namespace usdsearch --ignore-not-found
```

```bash
# Bash. Create the namespace once on the approved cluster.
kubectl create namespace usdsearch
```

Restrict traffic to the gateway and databases with network policies before installation. A ClusterIP can still be reached by other pods. Allow the indexer to reach the OpenID Connect provider and Storage, plus the optional services you select.

## Step 1. Find the Storage endpoints

Use the [Discovery port forwards](discovery.md#check-both-catalogs). In another terminal, read the internal catalog. Search needs the actual Storage endpoint in its configuration.

```bash
# Bash on the host running the Discovery port forwards.
curl -q -fsS http://127.0.0.1:28080/api/v2beta/services |
  jq -r '.services[] | select(.grpc.url != null) | [.name, .grpc.url] | @tsv'
```

Success: the output lists `storage-service` with a gRPC URL and, if Notifications is installed, `event-consumer-service`. If `curl` fails with `curl: (7)`, restart the [Discovery port forwards](discovery.md#check-both-catalogs).

| Catalog field read here | Type | Required | Meaning |
| --- | --- | --- | --- |
| `services[].name` | String | Yes | Kubernetes Service name, such as `storage-service`. |
| `services[].grpc.url` | String URL | No, absent for REST-only services | gRPC address of the Service. The command skips entries without it. |

Find the Storage Service and, for [Step 5](#step-5-index-changes-through-notifications-optional), Event Consumer. Supply each address as `host:port` without a scheme. The example uses the following values under `global.storage_api`.

| Connection | `grpc_endpoint` | `notifications_grpc_endpoint` | `ssl` |
| --- | --- | --- | --- |
| In-cluster with encrypted pod traffic | `storage-service.storage-apis.svc.cluster.local:8011` | `event-consumer-service.storage-apis.svc.cluster.local:50051` | `false` |
| [Protected TLS routes](ingress.md#apply-protected-routes) | `grpc.storage.example.com:443` | `grpc.events.example.com:443` | `true` |

Use the in-cluster endpoints only with verified network encryption such as service mesh mTLS. Otherwise use TLS and trusted certificates for both endpoints. Plaintext traffic exposes tokens and asset data.

## Step 2. Give Search a service identity

Before you begin this step, you need the issuer and API audience from [Authentication](authentication.md#register-the-api-and-its-clients) and the `usdsearch` namespace.

1. Create a dedicated service identity with permission to list the test folder, read its files and read metadata. The [example values](values/usd-search.yaml) disable thumbnail writes so the service identity can remain read-only. Success: your [Storage policies](permissions.md#configure-identity-and-policies) grant this identity's `oid` read access to the test folder and no write access.
2. Choose one authentication method from the following table. Result: you know the `type` value to set in [Step 3](#step-3-configure-indexing). Keep credentials out of chart values, Git, agent prompts and logs.

| Method | Configuration under `global.storage_api.authentication` |
| --- | --- |
| OpenID client credentials (recommended) | Set `type: openid` and `openid.token_url` to the tenant token endpoint. Search refreshes tokens automatically. |
| Static token for a test | Set `type: token`. Store only the `token` key in the Secret and rotate it before expiry. |
| Workload identity | Set `type: token` and enable `token_refresher`. Provide a token-vending sidecar as described in the [chart values](https://github.com/NVIDIA-Omniverse/usd-search/blob/566e4f075eb35960a42a4d1c5a8a5a4b4eddb5c2/helm/usdsearch/values.yaml). This requires Kubernetes 1.28 or later. Let the chart hook create the Secret. |

3. Create the `storage-api-credentials` Secret in `usdsearch` with the keys in the following table. If you use OpenID and a secret manager, create it there. Otherwise, point `CREDENTIALS` at a private directory containing one file per key, with no trailing newlines, and run the following command.

| Secret Key | Type | Required | Meaning |
| --- | --- | --- | --- |
| `client_id` | String | For `type: openid` | Service identity's application (client) ID. |
| `client_secret` | String | For `type: openid` | Service identity's client secret. |
| `scope` | String | For `type: openid` | Storage API audience with `/.default` appended. |
| `token` | String | For a static `type: token` | Access token; rotate it before expiry. |

```bash
# Bash. Use only for a new OpenID Secret with local credential files.
kubectl -n usdsearch create secret generic storage-api-credentials \
  --from-file=client_id="${CREDENTIALS:?}/client_id" \
  --from-file=client_secret="$CREDENTIALS/client_secret" \
  --from-file=scope="$CREDENTIALS/scope"
```

4. Check the key names without printing values:

```bash
# Bash. Lists key names only.
kubectl -n usdsearch get secret storage-api-credentials -o json | jq -r '.data | keys[]'
```

Success: `client_id`, `client_secret` and `scope`. If `kubectl create secret` reports `AlreadyExists`, inspect the existing Secret's keys with this command instead of replacing it.

(configure-the-indexer)=
## Step 3. Configure indexing

Before you begin this step, you need the endpoints from [Step 1](#step-1-find-the-storage-endpoints) and the Secret from [Step 2](#step-2-give-search-a-service-identity).

Edit `$VALUES/usd-search.yaml`, copied from [the repository example](values/usd-search.yaml). Replace the example storage root, endpoints and tenant. Keep all selected options in this one file so subsequent upgrades retain them.

| Field in `usd-search.yaml` | Type | Required Here | Meaning |
| --- | --- | --- | --- |
| `global.storage_backend_type` | String | Yes | `storage_api`. |
| `global.storage_api.grpc_endpoint` | String, `host:port` | Yes | Storage gRPC endpoint from [Step 1](#step-1-find-the-storage-endpoints), without a scheme. |
| `global.storage_api.ssl` | Boolean | Yes | `true` for TLS endpoints on port 443; `false` only on an encrypted pod network. |
| `global.storage_api.allowed_top_level_addresses` | Array of strings | No | Roots to index; see the `global.storage_api` settings table in [Step 3](#step-3-configure-indexing). |
| `global.storage_api.top_level_addresses_ttl` | Integer (seconds) | No | `3600` here; chart default `0`. |
| `global.storage_api.full_listing_enabled` | Boolean | No | `true` here. |
| `global.storage_api.re_scan_timeout` | String (seconds) | No | `"86400"` here; `"-1"` disables periodic scans. |
| `global.storage_api.authentication.enabled` | Boolean | Yes | `true`. |
| `global.storage_api.authentication.type` | String | Yes | `openid` or `token`. |
| `global.storage_api.authentication.secret_name` | String | Yes | `storage-api-credentials`. |
| `global.storage_api.authentication.openid.token_url` | String URL | For `openid` | Tenant token endpoint, `https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/token`. |
| `global.storage_api.notification_subscription_enabled` | Boolean | Step 5 only | `false` until Step 5. |
| `global.storage_api.notifications_grpc_endpoint` | String, `host:port` | Step 5 only | Event Consumer gRPC endpoint from [Step 1](#step-1-find-the-storage-endpoints). |
| `global.omniverse_discovery.enabled` | Boolean | Step 7 only | `false` until Step 7. |
| `global.ngcImagePullSecretName` | String | No | `""`; the public images need no pull secret. |
| `deepsearch.plugins.thumbnail_generation.active` | Boolean | Yes | `false` for read-only indexing. |
| `api-gateway.service.type` | String | Yes | `ClusterIP`. |
| `httpProxy.*` | Object | Step 6 only | Route settings; see [Step 6](#step-6-protect-the-gateway-with-ingress-optional). |
| `global.storage_api.thumbnail_metadata_fields` | Array of strings | No, chart default `[thumbnail_url]` | Metadata keys to try, in order, for an existing thumbnail URL. See [Thumbnails](#thumbnails). |
| `global.storage_api.thumbnail_style` | String | No, chart default `storage_api` | `storage_api` reads the URL from metadata; `nucleus` probes sibling files in `.thumbs`. |

| Setting under `global.storage_api` | Effect |
| --- | --- |
| `allowed_top_level_addresses` | List the bucket or container roots to index. Search calls `ListTopLevelAddresses`. An empty list selects every returned root. The filter does not grant or restrict Storage permissions. |
| `top_level_addresses_ttl` | The example refreshes roots every 3,600 seconds. The chart default of `0` resolves them once at startup. |
| `base_uri` | Use only as a fallback for a Storage implementation without root lookup. Setting it overrides the allowlist and root refresh. |
| `full_listing_enabled` and `re_scan_timeout` | Start with a full listing and rescan every 86,400 seconds. Use `"-1"` to disable periodic scans. See [step 5](#step-5-index-changes-through-notifications-optional) for event-driven updates. |

### Thumbnails

Search reads existing images from the `thumbnail_url` metadata field. Set `global.storage_api.thumbnail_metadata_fields` to an ordered list of alternate keys, or set `thumbnail_style: nucleus` under `global.storage_api` for sibling files in `.thumbs`. Search 1.5.1 cannot consume the [Thumbnail Service](thumbnails.md) association API directly. It can render assets for search without existing previews.

The chart normally writes generated thumbnails under `.thumbs` beside each asset. Keep `deepsearch.plugins.thumbnail_generation.active: false` for read-only indexing. Enable it only after granting the service identity write access to the intended output paths.

Check that no example identifiers remain before rendering:

```bash
# Bash. Expect no output.
grep -n '11111111-1111\|workspace-demo' "${VALUES:?}/usd-search.yaml"
```

(render-and-install)=
## Step 4. Install and verify

Before you begin this step, complete [Step 3](#step-3-configure-indexing) and confirm the GPU, storage and EULA prerequisites in [Before you begin](#before-you-begin).

Choose one chart source: [Get the NGC package](#get-the-ngc-package) or [Alternatively, build the chart from source](#alternatively-build-the-chart-from-source). Use the same terminal for the remaining Helm commands. Review the chart and image terms before using `global.accept_eula=true`. Keep rendered manifests private because they can contain generated credentials.

```bash
# Bash. Create a private working directory for either chart source.
umask 077
export SEARCH_WORK=$(mktemp -d "$HOME/usd-search.XXXXXXXX")
```

Success: `ls -ld "$SEARCH_WORK"` shows a new directory with mode `drwx------`.

### Get the NGC package

The [NGC Helm chart](https://catalog.ngc.nvidia.com/orgs/nvidia/teams/usdsearch/helm-charts/usdsearch) requires an NGC API key. The public Search images need no pull secret. For a private mirror, create a registry Secret in `usdsearch` and set `global.imagePullSecrets` and `api-gateway.image.pullSecrets` as described in the [chart README](https://github.com/NVIDIA-Omniverse/usd-search/blob/566e4f075eb35960a42a4d1c5a8a5a4b4eddb5c2/helm/usdsearch/README.md#packages-and-access).

```bash
# Bash in a private terminal. Helm reads the key from standard input.
export SEARCH_CHART="${SEARCH_WORK:?}/usdsearch-1.5.1.tgz"
(
  set +x
  set -euo pipefail
  export HELM_REPOSITORY_CONFIG="$SEARCH_WORK/ngc.yaml"
  export HELM_REPOSITORY_CACHE="$SEARCH_WORK/ngc-cache"
  trap 'rm -f "$HELM_REPOSITORY_CONFIG"' EXIT
  read -rsp 'NGC API key: ' key
  printf '\n'
  printf '%s\n' "$key" | helm repo add usdsearch https://helm.ngc.nvidia.com/nvidia/usdsearch \
    --username '$oauthtoken' --password-stdin
  helm pull usdsearch/usdsearch --version 1.5.1 --destination "$SEARCH_WORK"
)
```

Success: `ls "$SEARCH_WORK"` shows `usdsearch-1.5.1.tgz`. If `helm repo add` fails with `is not a valid chart repository or cannot be reached` and `401 Unauthorized`, check the NGC API key and that the username is the literal `$oauthtoken`. If `helm pull` fails with `chart "usdsearch" matching 1.5.1 not found in usdsearch index`, check that your NGC organization can access chart version 1.5.1.

### Alternatively, build the chart from source

Use this option to inspect or modify the [public chart](https://github.com/NVIDIA-Omniverse/usd-search/tree/566e4f075eb35960a42a4d1c5a8a5a4b4eddb5c2/helm/usdsearch). It uses the same published 1.5.1 application images.

Skip these steps if you downloaded the NGC package.

1. Check out the pinned chart source:

   ```bash
   # Bash.
   export SEARCH_CHART="${SEARCH_WORK:?}/source/helm/usdsearch"
   (
     set -euo pipefail
     rev=566e4f075eb35960a42a4d1c5a8a5a4b4eddb5c2
     git clone --filter=blob:none --no-checkout https://github.com/NVIDIA-Omniverse/usd-search.git "$SEARCH_WORK/source"
     git -C "$SEARCH_WORK/source" sparse-checkout set helm
     git -C "$SEARCH_WORK/source" checkout --detach "$rev"
     test "$(git -C "$SEARCH_WORK/source" rev-parse HEAD)" = "$rev"
   )
   ```

   Success: the subshell exits 0 and `$SEARCH_CHART/Chart.yaml` exists. If the `test` line fails, the subshell exits with status 1 and no message: the checkout is not the pinned revision. Clone again into a new `SEARCH_WORK`.

2. Add the dependency chart repositories:

   ```bash
   # Bash.
   (
     set -euo pipefail
     export HELM_REPOSITORY_CONFIG="${SEARCH_WORK:?}/repositories.yaml"
     export HELM_REPOSITORY_CACHE="$SEARCH_WORK/cache"
     helm repo add opensearch https://opensearch-project.github.io/helm-charts/
     helm repo add neo4j https://helm.neo4j.com/neo4j
   )
   ```

   Success: `"opensearch" has been added to your repositories` and the same line for `neo4j`. If Helm prints `is not a valid chart repository or cannot be reached`, check access to that repository URL.

3. Build the chart dependencies:

   ```bash
   # Bash.
   (
     set -euo pipefail
     export HELM_REPOSITORY_CONFIG="${SEARCH_WORK:?}/repositories.yaml"
     export HELM_REPOSITORY_CACHE="$SEARCH_WORK/cache"
     helm dependency build "${SEARCH_CHART:?}" --skip-refresh
   )
   ```

   Success: Helm ends with `Deleting outdated charts` and the subshell exits 0. If it fails, check access to the OpenSearch and Neo4j chart repositories.

### Install the private gateway

1. Check the context and release name:

   ```bash
   # Bash. Check the context and release name before installing.
   kubectl config current-context
   helm list -n usdsearch --all --filter '^usdsearch$'
   ```

   Expect the approved context and no existing release.

2. Check the chart version:

   ```bash
   # Bash.
   helm show chart "${SEARCH_CHART:?}" | grep '^appVersion:'
   ```

   Expect app version `1.5.1`.

3. Render the chart privately:

   ```bash
   # Bash. Keep the render private.
   helm template usdsearch "$SEARCH_CHART" -n usdsearch \
     -f "${VALUES:?}/usd-search.yaml" --set global.accept_eula=true > "${SEARCH_WORK:?}/render.yaml"
   ```

   Success: exit status 0 and a nonempty `render.yaml`. If Helm prints `Error:`, correct the value it names and render again.

4. Inspect the private render. Check the selected bucket, the `storage-api-credentials` Secret references, disabled thumbnail generation and a ClusterIP gateway. Confirm that no HTTPProxy is rendered:

   ```bash
   # Bash. Prints 0 while httpProxy.enabled is false.
   grep -c 'kind: HTTPProxy' "${SEARCH_WORK:?}/render.yaml"
   ```

   Expect `0`. Stop on a mismatch.

5. Install the selected chart once:

   ```bash
   # Bash.
   helm install usdsearch "$SEARCH_CHART" -n usdsearch \
     -f "$VALUES/usd-search.yaml" --set global.accept_eula=true --wait --timeout 30m
   ```

   Expect `STATUS: deployed`. If Helm stops with `context deadline exceeded` after the 30-minute timeout, run step 7 to find Pending pods or unbound claims; GPU and volume prerequisites are listed in [Before you begin](#before-you-begin).

6. Check the release:

   ```bash
   # Bash.
   helm status usdsearch -n usdsearch
   ```

   Expect `STATUS: deployed`. For `STATUS: failed`, continue with step 7 to find the failing workload.

7. Check the workloads and volume claims:

   ```bash
   # Bash.
   kubectl -n usdsearch get pods,pvc
   ```

   Require ready workloads and `Bound` claims. For `Pending` pods or claims, run `kubectl -n usdsearch get events --sort-by=.metadata.creationTimestamp` and see [Connect to Kubernetes](troubleshooting.md#connect-to-kubernetes).

8. Run the chart's connection tests:

   ```bash
   # Bash.
   helm test usdsearch -n usdsearch --timeout 15m
   ```

   Require `Phase: Succeeded` for every test, including the Storage connection check. For `Phase: Failed`, see [Troubleshooting](#troubleshooting).

9. Confirm that the indexer can list the folder containing your test asset:

   ```bash
   # Bash. Enter the full folder URL ending in a slash.
   read -r -p 'Storage folder: ' STORAGE_FOLDER
   POD=$(kubectl -n usdsearch get pods -l deepsearch.service.name=info-endpoint \
     -o jsonpath='{.items[0].metadata.name}')
   kubectl -n usdsearch exec "${POD:?}" -- python -m usdsearch.admin.tools ls "${STORAGE_FOLDER:?}" --verbose
   ```

   Look for the test file's URI and a nonzero item count. Listing proves the service identity can read the folder. Wait for indexing before searching. If the listing shows no items or the command fails, use the folder-listing and `UNAUTHENTICATED` rows in [Troubleshooting](#troubleshooting).

### Verify a known asset

The private gateway requires no user token. The queries send these `search_hybrid` request fields and read these response fields:

| Field | Type | Required Here | Meaning |
| --- | --- | --- | --- |
| `hybrid_text_query` | String | Text query | Description of the asset. |
| `limit` | Integer | Text query | Maximum number of hits, `5` here. |
| `file_name` | String | Exact check | File name of the test asset. |
| `return_metadata` | Boolean | Exact check | `true` to include asset metadata. |
| `return_images` | Boolean | Exact check | `false` to omit thumbnails. |
| `hits` (response) | Array | Read by both checks | Matching assets. |
| `hits[].source.base_key`, `.url`, `.path` (response) | String | Read by the exact check | Asset address; the check accepts whichever field is present. |

1. Start a loopback forward to the gateway:

   ```bash
   # Bash. Keep this loopback forward running in its own terminal.
   kubectl -n usdsearch port-forward --address 127.0.0.1 service/usdsearch-api-gateway 28082:80
   ```

   Expect a line starting `Forwarding from 127.0.0.1:28082`. If the command exits instead, check that the `usdsearch-api-gateway` Service exists with `kubectl -n usdsearch get service usdsearch-api-gateway`.

2. In another terminal on the same host, try a description of the asset:

   ```bash
   # Bash. Replace chair with a description of your test asset.
   gateway=http://127.0.0.1:28082
   curl -q -fsS -H 'Content-Type: application/json' \
     -d '{"hybrid_text_query":"chair","limit":5}' "$gateway/search_hybrid" | jq '.hits'
   ```

   Expect a JSON array of hits. For `curl: (7)`, restart the forward from step 1. For `curl: (22)`, the gateway returned an HTTP error; check its pods in [step 7 of Install the private gateway](#install-the-private-gateway).

3. Check the asset's exact address by filename:

   ```bash
   # Bash. A missing result or a file with the same name in another bucket fails.
   (
     set -euo pipefail
     read -r -p 'Full address of the indexed test asset: ' EXPECTED_ASSET
     test -n "$EXPECTED_ASSET"
     jq -n --arg name "${EXPECTED_ASSET##*/}" \
       '{file_name:$name, return_metadata:true, return_images:false}' |
       curl -q -fsS -H 'Content-Type: application/json' --data-binary @- \
         http://127.0.0.1:28082/search_hybrid |
       jq -e --arg expected "$EXPECTED_ASSET" \
         'any(.hits[]; (.source.base_key // .source.url // .source.path) == $expected)'
   )
   ```

   Expect `true`. An empty result makes `jq` print `false` and exit with status 1. Check the crawler and allowlist before retrying, as in the exact-address row of [Troubleshooting](#troubleshooting).

4. Stop the forward with Ctrl+C in its terminal.

   Result: `curl http://127.0.0.1:28082` fails with `curl: (7)`.

You can finish here or add the optional integrations in [Step 5](#step-5-index-changes-through-notifications-optional), [Step 6](#step-6-protect-the-gateway-with-ingress-optional) and [Step 7](#step-7-register-search-with-discovery-optional).

(real-time-indexing)=
## Step 5. Index changes through Notifications (optional)

Before you begin this step, complete [Notification Services](notifications.md#verify-delivery) through a delivered event. The indexer needs read access to the same paths as its subscription.

1. In `$VALUES/usd-search.yaml`, set `global.storage_api.notification_subscription_enabled: true`. Result: `grep -n notification_subscription_enabled "$VALUES/usd-search.yaml"` shows `true`.
2. Confirm `notifications_grpc_endpoint` matches the Event Consumer address from [Step 1](#step-1-find-the-storage-endpoints).
3. Reapply the complete private file:

   ```bash
   # Bash. Reapply the complete private file after each change.
   helm upgrade usdsearch "${SEARCH_CHART:?}" -n usdsearch \
     -f "${VALUES:?}/usd-search.yaml" --set global.accept_eula=true --wait --timeout 30m
   ```

   Expect `STATUS: deployed`. If Helm stops with `UPGRADE FAILED`, run `kubectl -n usdsearch get pods,events` and see [Troubleshooting](#troubleshooting).

4. Upload a second uniquely named asset after startup. Expect the upload to succeed through Storage.
5. Repeat [the exact-address check](#verify-a-known-asset) with its URL. Expect `true`. For `false`, see the exact-address row in [Troubleshooting](#troubleshooting).
6. Change the asset. Repeat the exact-address check. Expect `true`.
7. Delete the disposable copy. Check the crawler logs with `kubectl -n usdsearch logs -l deepsearch.service.name=deepsearch-crawler` for indexing progress.

With subscriptions enabled, Search ignores `re_scan_timeout`. Keep `full_listing_enabled: true` to index existing content at startup. Turn it off only for an events-only index. With both mechanisms disabled, nothing enters the index. A missing search hit alone does not prove a delete event arrived, because Search also checks whether results still exist.

Subscriptions keep their original root list. After adding a bucket or missing events during an outage, confirm full listing is enabled and restart the crawler to reconcile the index.

```bash
# Bash. Restart only the crawler in this test installation.
kubectl -n usdsearch rollout restart deployment -l deepsearch.service.name=deepsearch-crawler
kubectl -n usdsearch rollout status deployment -l deepsearch.service.name=deepsearch-crawler
```

Expect `successfully rolled out` for each crawler deployment. If `rollout status` reports `exceeded its progress deadline`, inspect `kubectl -n usdsearch get pods,events` before retrying.

(protected-search)=
## Step 6. Protect the gateway with ingress (optional)

Keep the ClusterIP private unless you need external clients. Before you begin this step, confirm that **all users admitted to the route may see every indexed asset**. Restrict the route to that audience. Recheck the [Ingress Access](ingress.md#apply-protected-routes) configuration. Provision the Search hostname in DNS and the corresponding TLS Secret in `usdsearch`.

1. Verify the extension and the certificate:

   ```bash
   # Bash. Verify the extension and the certificate in their respective namespaces.
   kubectl -n storage-apis get extensionservice auth-extension
   kubectl -n usdsearch get secret usdsearch-cert -o jsonpath='{.type}{"\n"}'
   ```

   Expect an `auth-extension` row and `kubernetes.io/tls`.

2. In the private file, set the route fields in the following table. Keep TLS and authorization enabled. If the gateway uses a path prefix, also set `httpProxy.path` and include the prefix in the client URL; otherwise leave `httpProxy.path` unset. Result: the private file contains every row.

   | Field | Type | Required Here | Value |
   | --- | --- | --- | --- |
   | `httpProxy.enabled` | Boolean | Yes | `true`. |
   | `httpProxy.fqdn.host`, `.domain` | Strings | Yes | Search hostname, `usdsearch` and `example.com` in the example. |
   | `httpProxy.tls.enabled`, `.secretName` | Boolean, string | Yes | `true` and `usdsearch-cert`. |
   | `httpProxy.authExtension.enabled` | Boolean | Yes | `true`. |
   | `httpProxy.authExtension.extensionRef.name`, `.namespace` | Strings | Yes | `auth-extension` and `storage-apis`. |
   | `httpProxy.corsPolicy.allowOrigin` | Array of strings | For browser clients | The approved browser origins only. |
   | `httpProxy.path` | String | With a path prefix | The gateway's path prefix. The chart default is `/`. |

3. Apply the protected proxy:

   ```bash
   # Bash. Apply the protected proxy.
   helm upgrade usdsearch "${SEARCH_CHART:?}" -n usdsearch \
     -f "${VALUES:?}/usd-search.yaml" --set global.accept_eula=true --wait --timeout 30m
   ```

   Expect `STATUS: deployed`. If rendering fails with `httpProxy.authExtension.enabled=true requires httpProxy.tls.enabled=true: Contour authorizes only virtual hosts that terminate TLS`, set `httpProxy.tls.enabled: true`.

4. Check the proxy status:

   ```bash
   # Bash.
   kubectl -n usdsearch get httpproxy
   ```

   Require STATUS `valid`. If it is `invalid`, check the TLS Secret name and `extensionRef`.

5. Test anonymous and authorized access. Check the hostname against your approved route before sending a token. Set these variables first:

   | Variable | Type | Required | Value |
   | --- | --- | --- | --- |
   | `SEARCH_URL` | HTTPS URL | Yes | Verified Search base URL without a trailing slash. |
   | `AUTH_CONFIG` | File path | Yes | An authorized user's [private curl file](ingress.md#prepare-private-client-credentials). |

   ```bash
   # Bash on an external test client. Require anonymous denial before signing in.
   (
     set -euo pipefail
     url="${SEARCH_URL:?Set the approved HTTPS base URL}/search_hybrid"
     body='{"hybrid_text_query":"chair","limit":5}'
     code=$(curl -q --proto '=https' -sS -o /dev/null -w '%{http_code}' \
       -H 'Content-Type: application/json' -d "$body" "$url")
     printf 'Anonymous status: %s\n' "$code"
     test "$code" = 401
     curl -q --proto '=https' --config "${AUTH_CONFIG:?}" -fsS \
       -H 'Content-Type: application/json' -d "$body" "$url" | jq -e '.hits | type == "array"'
   )
   ```

   Expect `Anonymous status: 401` and then `true`. An empty array confirms the response shape only. Repeat the [known-asset query](#verify-a-known-asset) through this route to verify content. If the anonymous call succeeds, the block prints `Anonymous status: 200` and exits; disable the route and check the extension binding before proceeding.

(check-discovery-registration)=
## Step 7. Register Search with Discovery (optional)

Skip this step when clients use the gateway directly. A private index can stay unregistered with `global.omniverse_discovery.enabled: false`. Ingress and registration are independent choices. Confirm an exact asset address through the private gateway before enabling either one.

Before you begin this step, check the operator version. The published integration requires Auto Discovery 1.3.0 or later. If you build the operator from this repository, it is 1.3.1 and already queries services that have only a REST port (added in 1.3.0) and watches several namespaces (added in 1.2.0), per the [operator changelog](../../../discovery/reference/discovery-service/operator/CHANGELOG.md). If you run an older operator, upgrade it before continuing. Also confirm that the [operator](../../../discovery/reference/discovery-service/operator/README.md) can reach the gateway's HTTP port and that the installer can manage Roles and RoleBindings in both namespaces.

| Field | Type | Required Here | Value |
| --- | --- | --- | --- |
| `config.kubeNamespace` in `discovery.yaml` | String (comma-separated) or array of strings | Yes | `[storage-apis, usdsearch]` plus any namespaces you already watch. |
| `rbac.clusterWide` in `discovery.yaml` | Boolean, default `false` | Yes | `false`: one Role and RoleBinding per watched namespace. |
| `global.omniverse_discovery.enabled` in `usd-search.yaml` | Boolean | Yes | `true`. |

1. In `$VALUES/discovery.yaml`, set `config.kubeNamespace` and `rbac.clusterWide` to the values in the table, preserving any namespaces you already watch. Result: `grep -n 'kubeNamespace\|clusterWide' "$VALUES/discovery.yaml"` shows both values.
2. Apply the operator changes from the repository root with the same [protected Discovery settings](ingress.md#apply-protected-routes):

   ```bash
   # Bash. Preserve the original image and ingress settings.
   helm upgrade auto-discovery-service \
     discovery/reference/discovery-service/operator/helm/auto-discovery-service \
     -n storage-apis -f "${VALUES:?}/discovery.yaml" -f "$VALUES/discovery-auth.yaml" \
     -f "$VALUES/images/discovery.yaml" --wait
   ```

   Expect `STATUS: deployed`. If Helm stops with `UPGRADE FAILED`, follow [Discovery Service](discovery.md) for the operator's checks before continuing.

3. Set `global.omniverse_discovery.enabled: true` in `$VALUES/usd-search.yaml`. Result: `grep -n 'omniverse_discovery' -A1 "$VALUES/usd-search.yaml"` shows `enabled: true`.
4. Reapply Search:

   ```bash
   # Bash. Enabling capabilities restarts the gateway.
   helm upgrade usdsearch "${SEARCH_CHART:?}" -n usdsearch \
     -f "${VALUES:?}/usd-search.yaml" --set global.accept_eula=true --wait --timeout 30m
   kubectl -n usdsearch rollout status deployment/usdsearch-api-gateway
   ```

   Expect `successfully rolled out`. If Helm stops with `UPGRADE FAILED`, run `kubectl -n usdsearch get pods,events`. The gateway now serves `GET /v1beta/services`. If you later change the routes, restart the gateway deployment so its advertised capabilities match.

5. Restart the [Discovery port forwards](discovery.md#check-both-catalogs) after upgrading the operator. Expect `Forwarding from 127.0.0.1:28080` and `Forwarding from 127.0.0.1:28081`.
6. Check both catalogs. The filter reads these catalog fields:

   | Field | Type | Required | Expected Value |
   | --- | --- | --- | --- |
   | `services[].name` | String | Yes | `usdsearch-api-gateway` |
   | `services[].rest.endpoints[].name` | String | Yes | `usdsearch.search_hybrid` |
   | `services[].rest.endpoints[].versions.v1.path` | String | Yes | `/search_hybrid` |
   | `services[].rest.url` | String URL | Yes | On the external catalog, your protected `SEARCH_URL` |

   ```bash
   # Bash on the forwarding host. Set SEARCH_URL only if you enabled step 6.
   (
     set -euo pipefail
     filter='[.services[] | select(.name == "usdsearch-api-gateway") |
       select(any(.rest.endpoints[]?; .name == "usdsearch.search_hybrid" and
         .versions.v1.path == "/search_hybrid")) | .rest.url]'
     curl -q -fsS http://127.0.0.1:28080/api/v2beta/services | jq -e "$filter"' | length == 1'
     if [[ -n ${SEARCH_URL:-} ]]; then
       curl -q -fsS http://127.0.0.1:28081/api/v2beta/services |
         jq -e --arg url "$SEARCH_URL" "$filter"' | . == [$url]'
     else
       curl -q -fsS http://127.0.0.1:28081/api/v2beta/services | jq -e "$filter"' | length == 0'
     fi
   )
   ```

   Expect `true` twice. The internal catalog should include the gateway. The external catalog should advertise only the protected URL from [Step 6](#step-6-protect-the-gateway-with-ingress-optional), or omit Search if you kept it private. If a check prints `false`, see the catalog row in [Troubleshooting](#troubleshooting).

```{note}
**Navigator compatibility.** Search advertises `usdsearch.search_hybrid` at `v1`. [Navigator in this checkout](../../../examples/navigator-ui/src/hooks/useServiceApi.ts) looks for `usdsearch` at `v3`. The gateway can return results even when Navigator hides its search controls. Report browser and API checks separately.
```

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `helm test` hangs or reports `Phase: Failed` for the Storage connection check | Use a bare host and port. Match `ssl` to the listener. Verify network policies between namespaces. |
| Listing succeeds but rendering fails on port 443 | Use TLS on 443. Verify that GPU jobs can reach Storage and trust its certificate. |
| Indexer receives `UNAUTHENTICATED` | Compare issuer, audience and scope. Check token expiry and the Secret keys in `usdsearch`. |
| The exact-address check prints `false`, or the folder listing shows no items | Run the folder listing. Check the allowlist against served roots, permissions, crawler logs and listing or subscription settings. |
| A new root is missing | Check the root refresh interval. Restart the crawler for running subscriptions. |
| Thumbnails are missing | Check metadata URLs, sibling paths and write permissions if generation is enabled. |
| The Step 7 catalog check prints `false` | Check REST capability support, watched namespaces, operator RBAC and the named HTTP port. Verify the HTTPProxy for external access. |
| Authorized requests receive `401` | Check the user token against the auth extension's audience and issuer. The indexer's credentials are separate. |
| The anonymous check prints `Anonymous status: 200` | Disable the route (`httpProxy.enabled: false`), then check `httpProxy.authExtension` and the ExtensionService. |
| `kubectl get httpproxy` shows STATUS `invalid` | Check the TLS Secret name, the hostname and `extensionRef`. |
| A local check fails with `curl: (7)` | Restart the port forward it uses (Discovery on 28080/28081 or the gateway on 28082). |
| `helm install` or `helm upgrade` stops with `context deadline exceeded` | Run `kubectl -n usdsearch get pods,pvc,events`. Check for Pending pods, unbound claims and image pull errors, then rerun with the same private file. |

When retiring the experiment, follow [Wrapping Up](wrapping-up.md) and the [companion cleanup instructions](https://github.com/NVIDIA-Omniverse/usd-search/blob/566e4f075eb35960a42a4d1c5a8a5a4b4eddb5c2/helm/usdsearch/README.md#uninstall). Remove the Search namespace from the operator's watch list before retiring that namespace. Review retained indexes, volumes and credentials.

<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Requirements

Use the service sources, contracts and charts in one checkout. Record `git rev-parse HEAD` and the [component revisions](../../../SOURCE_VERSIONS.md). Check package and wire versions separately. For example, the [Metadata changelog](../../../metadata/api/CHANGELOG.md) maps the package release to its OpenAPI document version. Choose the [v1beta](../../../metadata/api/openapi/metadata/v1beta/metadata-api.yaml) or [v1beta2](../../../metadata/api/openapi/metadata/v1beta2/metadata-api.yaml) contract before generating a client. A chart version of `0.0.0` is a packaging placeholder. Do not assume the latest published images match this source.

## Choose the environment

Start with a Kubernetes cluster on a private test network. Restrict traffic to trusted callers until [authentication](authentication.md) and [permissions](permissions.md) pass. Use a separate cluster or a dedicated namespace with network policies.

| Capability | Required infrastructure | Ready when |
| --- | --- | --- |
| Build and install | [Build host](build.md#prepare-the-build-host), writable image registry, Kubernetes, Helm 3, kubectl, Bash, curl, jq, uv | Nodes can pull your images. You can create namespaced roles and workloads. |
| Storage and Metadata | Test S3 bucket or Azure Blob container, scoped backend identity, PostgreSQL for this Metadata example | The identity can read and write the test prefix. The database user owns its schema. |
| External access | Contour with HTTPProxy and ExtensionService resources, DNS, trusted TLS certificates, OpenID Connect provider | Test names resolve privately. Certificates cover REST and gRPC names. |
| Identity and policies | Entra app registrations, Microsoft Graph grants and dedicated PostgreSQL databases | A writer, reader and ungranted test user have distinct IDs. |
| Events and previews | RabbitMQ with management API, a dedicated virtual host, Storage change feed and service identities | Publishers and consumers have separate credentials. The change feed is delivering events. |
| [USD Search (experimental)](usd-search.md) | USD Search 1.5.1, two GPUs, 32 CPU cores, 128 GB RAM, persistent volumes and encrypted transport | The service identity can read only content shared by the entire search audience. |
| Live Edit | [Public ovlive source](live-edit.md), durable Valkey and two authorized clients | The clients can access the same base layer. |

## Managed Kubernetes

If your cluster is already configured, go straight to [Select a test cluster](#select-a-test-cluster). Otherwise use the provider documentation for setup and access.

| Provider | Cluster setup | Connect kubectl |
| --- | --- | --- |
| Amazon EKS | [Get started with EKS](https://docs.aws.amazon.com/eks/latest/userguide/getting-started.html) | [Create a kubeconfig](https://docs.aws.amazon.com/eks/latest/userguide/create-kubeconfig.html) |
| Azure AKS | [Deploy an AKS cluster](https://learn.microsoft.com/en-us/azure/aks/learn/quick-kubernetes-deploy-cli) | [Connect to the cluster](https://learn.microsoft.com/en-us/azure/aks/learn/quick-kubernetes-deploy-cli#connect-to-the-cluster) and [check kubeconfig access](https://learn.microsoft.com/en-us/azure/aks/control-kubeconfig-access) |

This guide begins with authorized access to a private test cluster. Check the capabilities above separately. Access to Kubernetes does not grant registry pulls, [backend access](storage.md#use-workload-identity) or permission to read files through the Storage API.

## Select a test cluster

Before you begin, use a kubeconfig containing only the intended test context. In each new terminal, select that file again. Start from the workspace root. Do not change an existing deployment to follow this guide.

```bash
# Run in a Bash terminal.
read -r -p 'Absolute path to test kubeconfig: ' KUBECONFIG
export KUBECONFIG="${KUBECONFIG:?}"
kubectl config get-contexts -o name
kubectl config current-context
kubectl get nodes
kubectl auth can-i create deployments -n storage-apis
kubectl auth can-i create roles -n storage-apis
kubectl get namespace storage-apis --ignore-not-found
```

Expect only the intended context, that same current context, Ready nodes, two `yes` results and no existing namespace. Stop on any other result. Check [cluster access](troubleshooting.md#connect-to-kubernetes) before continuing.

## Prepare the values directory

Confirm you can create the namespace and manage the resources in your selected charts. The two permission checks above cover only Deployments and Roles. After verifying the target, create the namespace once. From the repository root, copy the [example overrides](#choose-your-overrides) into a new private directory. Keep this shell open. Record its printed path so that you can export `VALUES` again in another shell.

```bash
# Run in a Bash terminal.
unset VALUES
prepare_workspace() {
  local directory
  [[ -f ${KUBECONFIG:-} ]] || return 1
  umask 077
  directory=$(mktemp -d "$HOME/workspace-values.XXXXXXXX") || return 1
  cp docs/getting_started/full/values/*.yaml "$directory/" || return 1
  kubectl create namespace storage-apis || return 1
  export VALUES="$directory"
  printf 'Values directory: %s\n' "$VALUES"
}
prepare_workspace
```

Expect `namespace/storage-apis created` and a directory containing the YAML files. Stop if the command fails or no path prints. For `AlreadyExists`, choose an unused test cluster. Edit the copies only. Example domains and repeated-digit identifiers describe a fictional deployment. Replace them with the same tenant, audience, clients, principals and storage addresses throughout. Reference Secrets by name. If your registry needs a pull secret, create it in this namespace using your secret manager and set each chart's pull-secret field.

| Input | Type | Required | Value and purpose |
| --- | --- | --- | --- |
| `KUBECONFIG` | File path | Yes | Single test context used by Helm and kubectl |
| `VALUES` | Directory path | Yes | Per-service site configuration. Generated image files go in `images/`. |
| `image.pullSecrets` | Array of objects | For private images | Each `name` is a string naming an existing registry Secret. Verify the rendered pod's `imagePullSecrets`. |

## Choose your overrides

Edit only the files for the services you plan to install. The links download the examples from this guide's source revision. Use the copies under `$VALUES` when running Helm.

| Task | Files in `docs/getting_started/full/values` |
| --- | --- |
| Connect a bucket and advertise it | [storage.yaml](values/storage.yaml), [discovery.yaml](values/discovery.yaml) |
| Verify users and policies | [auth.yaml](values/auth.yaml), [userinfo.yaml](values/userinfo.yaml), [permissions.yaml](values/permissions.yaml) |
| Protect public routes | [storage-auth.yaml](values/storage-auth.yaml), [discovery-auth.yaml](values/discovery-auth.yaml), [permissions-route.yaml](values/permissions-route.yaml) |
| Send changes and generate previews | [aggregation.yaml](values/aggregation.yaml), [consumer.yaml](values/consumer.yaml), [storage-events.yaml](values/storage-events.yaml), [thumbnails.yaml](values/thumbnails.yaml) |
| Add web clients and live sessions | [navigator.yaml](values/navigator.yaml), [permission-ui.yaml](values/permission-ui.yaml), [live-edit.yaml](values/live-edit.yaml) |
| Index shared content in a dedicated `usdsearch` namespace | [usd-search.yaml](values/usd-search.yaml) |

Continue to [build and publish the selected images](build.md). For an existing build, check [the registry handoff](build.md#move-images-to-a-shared-cluster) before installing any chart.

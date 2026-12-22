<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Deploy Discovery Service

This is the MicroK8s path: the [adapter](get-started.md) runs on MicroK8s, a single-node Kubernetes distribution, as set up in [Deploy Storage Service](deploy-storage.md). This page installs **static Discovery**: the [static Discovery chart](../../../discovery/reference/discovery-service/chart/helm/) (`discovery-service`, chart version 2.4.1-rc.6 in this checkout), which runs NGINX and serves a fixed catalog of service addresses from its Helm values. Clients read that catalog to find Storage. It is not the [Auto Discovery operator](../full/discovery.md) of the Full Deployment.

**Before you begin**

- Create the new, owned `storage-demo` namespace and complete the [Storage rollout and image checks](deploy-storage.md).
- Keep the selected client ports (18011, 15051 and 18080) fixed and available.
- Install Helm 3, as listed in the [requirements](requirements.md).
- Make sure the MicroK8s node can pull the chart's default `nginx:1.31` image (`image.repository` and `image.tag` in the chart's [values file](../../../discovery/reference/discovery-service/chart/helm/values.yaml)).

**Prompt**

```text
Follow docs/getting_started/developer/configure-discovery.md.
Explain the advertised addresses. Install static Discovery in the
verified namespace, then show the Service port and the remaining client
check.
```

The adapter is the `local-filesystem-service` program from [Build the Adapter Wheel](get-started.md); it implements only the Storage API (REST and gRPC) over a local directory. The Auto Discovery operator builds its catalog by calling a separate [Discovery capabilities API](../discovery.md) on each registered service, and this adapter does not implement that API. Use static Discovery to publish just the adapter.

The {download}`catalog values <discovery-values.yaml>` advertise REST on `127.0.0.1:18011` and gRPC on `127.0.0.1:15051`. These addresses are for the client on your workstation. [Connect the MicroK8s Services](deploy-the-stack.md) forwards them to the pod.

The supplied values have this schema; endpoint ports are strings and `tls` is a Boolean:

| Values field | Type | Required value here |
| --- | --- | --- |
| `discovery.services` | Array of objects | One Storage entry. |
| `discovery.services[].id` | String | `storage-service-01`, unique in this catalog. |
| `discovery.services[].name` | String | `Filesystem example`. |
| `discovery.services[].type` | String | `storage`. |
| `discovery.services[].endpoints.grpc.host`, `discovery.services[].endpoints.rest.host` | Hostname/IP strings | `127.0.0.1`, resolved on the client workstation. |
| `discovery.services[].endpoints.grpc.port`, `discovery.services[].endpoints.rest.port` | Strings | `"15051"`, `"18011"` respectively. |
| `discovery.services[].endpoints.grpc.path`, `discovery.services[].endpoints.rest.path` | Strings | Empty strings; use the endpoint root. |
| `discovery.services[].endpoints.grpc.tls`, `discovery.services[].endpoints.rest.tls` | Booleans | `false` for this private unauthenticated example. `true` would advertise `https`. |

The chart builds each advertised URL as `http[s]://{host}[:{port}]/{path}`. Its Service listens on port 8080 (`service.ports.http`) and serves the catalog at `/api/v1/services`. This page keeps these chart defaults from the [values file](../../../discovery/reference/discovery-service/chart/helm/values.yaml):

| Chart value | Type | Default | Meaning |
| --- | --- | --- | --- |
| `image.repository` | String | `nginx` | Container image repository for static Discovery. |
| `image.tag` | String | `1.31` | Image tag to deploy; overrides the chart `appVersion`. |
| `image.pullPolicy` | String: `Always`, `Never` or `IfNotPresent` | `IfNotPresent` | When the node pulls the image. |
| `service.type` | String: `ClusterIP`, `NodePort` or `LoadBalancer` | `ClusterIP` | Kubernetes Service type; reachable only inside the cluster or through a forward. |
| `service.ports.http` | Integer | `8080` | Service port that serves the catalog. |

1. From the repository root, install the chart into the same MicroK8s cluster using its kubeconfig. Keep the temporary file private.

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     # Restrict the temporary kubeconfig to this user.
     umask 077
     config=$(mktemp)
     trap 'rm -f "$config"' EXIT
     microk8s config > "$config"
     # Publish only the local adapter at the client-facing ports.
     helm upgrade --install discovery-service discovery/reference/discovery-service/chart/helm \
       --kubeconfig "$config" -n storage-demo \
       -f docs/getting_started/developer/discovery-values.yaml --wait
   )
   ```

   Expect `STATUS: deployed` in the Helm output.

2. Check the Service:

   ```bash
   # Run in a Bash terminal.
   microk8s kubectl -n storage-demo get service discovery-service
   ```

   Confirm that the Service lists port `8080/TCP`. If kubectl reports that the Service is not found, or it lists another port, check that step 1 printed `STATUS: deployed` in namespace `storage-demo` and that your values file does not override `service.ports.http`, then repeat step 1.

Installation is complete only after the [strict catalog check](deploy-the-stack.md#verify-the-connection) passes; an existing Service alone does not prove its content or destination. If you change a forwarded port, update the matching catalog entry and repeat the Helm command.

| Symptom | Cause | Fix |
| --- | --- | --- |
| Helm fails with `context deadline exceeded` | The static Discovery pod did not become ready before `--wait` timed out | Run `microk8s kubectl -n storage-demo get pods,events` and fix the reported problem, then repeat step 1. |
| The static Discovery pod shows `ImagePullBackOff` | The node cannot pull `nginx:1.31` | Restore the node's registry access, then repeat step 1. |
| Helm fails with `another operation (install/upgrade/rollback) is in progress` | An earlier Helm command on this release has not finished | Check `helm history discovery-service` with the same kubeconfig and namespace before retrying. |
| The strict catalog check prints `false` | The values file differs from the forwarded ports | Compare `discovery-values.yaml` with the [client listener table](deploy-the-stack.md) and repeat step 1. |

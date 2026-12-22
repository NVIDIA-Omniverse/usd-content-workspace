<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Deploy Storage Service

This is the MicroK8s path: MicroK8s is a single-node Kubernetes distribution, and every command uses its bundled `microk8s kubectl`. On this page, **Storage Service** means the `storage-service` Deployment and Service that run the Python adapter you built, not the Rust reference Storage Service.

**Before you begin**

- Complete the [unused namespace and port checks](requirements.md). The namespace `storage-demo` must not exist.
- [Import the freshly built image](containerize.md#import-into-microk8s) successfully, and keep its recorded `sha256:` image ID.
- Return to the repository root.

**Prompt**

```text
Follow docs/getting_started/developer/deploy-storage.md.
Check the dedicated node and unused namespace. Deploy the adapter and
report the claim, pod readiness and image comparison. Stop if they
differ.
```

The {download}`Storage manifest <storage.yaml>` creates a fresh 10 GiB persistent volume claim (PVC), one Python adapter replica and a ClusterIP Service. The pod mounts the volume at `/data/storage` and uses `file-storage://fileservice` as its base URI.

| Manifest field | Type | Value in `storage.yaml` | Meaning |
| --- | --- | --- | --- |
| PVC `storage-demo-data`: `storageClassName` | String | `microk8s-hostpath` | MicroK8s hostpath storage on the node's disk. |
| PVC: `accessModes` | List of strings | `[ReadWriteOnce]` | One node mounts the volume read-write. |
| PVC: `resources.requests.storage` | Quantity | `10Gi` | Requested capacity. |
| Deployment `storage-service`: `replicas` | Integer | `1` | One adapter pod. |
| Deployment: `strategy.type` | String | `Recreate` | The old pod stops before a new one mounts the claim. |
| Container `image` | String | `storageapi_localfilesystem_service:local` | The tag you built and imported. |
| Container `imagePullPolicy` | String | `Never` | Run only the image already on the node. |
| Env `REDIRECT_HOST` | URL string | `"http://127.0.0.1"` | Host in redirect URLs sent to clients. |
| Env `REDIRECT_PORT` | Integer as a string | `"18011"` | Port in redirect URLs; the client-side REST port. |
| Container `args` | List of strings | `--http-port 18011 filesystem --static-dir /data/storage` | REST listener port, backend and storage directory. |
| Container `ports` | Named ports | `http` 18011, `grpc` 50051 | Pod ports that the Service targets. |
| Pod `securityContext` | Object | `runAsNonRoot: true`, `runAsUser: 1000`, `fsGroup: 1000` | Runs as a non-root user that can write the volume. |
| Service `storage-service`: `type` | String | `ClusterIP` | Reachable only inside the cluster or through a forward. |
| Service `ports` | List | `http` 8011 → `http`, `grpc` 50051 → `grpc` | Service ports mapped to the named pod ports. |

1. Create a fresh namespace so existing resources stay untouched:

   ```bash
   # Run in a Bash terminal.
   microk8s kubectl create namespace storage-demo
   ```

   Expect `namespace/storage-demo created`. If you see `Error from server (AlreadyExists): namespaces "storage-demo" already exists`, stop and resolve ownership; do not skip namespace creation to overwrite another deployment.

2. Create the claim, deployment and internal Service:

   ```bash
   # Run in a Bash terminal.
   microk8s kubectl -n storage-demo apply -f docs/getting_started/developer/storage.yaml
   ```

   Expect one `created` line each for `persistentvolumeclaim/storage-demo-data`, `deployment.apps/storage-service` and `service/storage-service`. Stop on an apply error and resolve it before proceeding.

3. Wait for the rollout:

   ```bash
   # Run in a Bash terminal.
   microk8s kubectl -n storage-demo rollout status deployment/storage-service
   ```

   Expect `deployment "storage-service" successfully rolled out`. A failed rollout ends with an error such as `exceeded its progress deadline`; see the symptom table at the end of this page.

4. List the resources:

   ```bash
   # Run in a Bash terminal.
   microk8s kubectl -n storage-demo get pvc,pods,service
   ```

   Expect the claim to be `Bound` and the pod to show `1/1` Ready.

Then compare the image actually running with the image you built:

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  # Identify the image the runtime actually started.
  microk8s kubectl -n storage-demo get pods -l app=storage-service \
    -o jsonpath='{range .items[*]}{.status.containerStatuses[0].imageID}{"\n"}{end}'
  docker image inspect --format '{{.Id}}' storageapi_localfilesystem_service:local
)
```

Expect the same `sha256:` image ID, allowing for a runtime prefix such as `containerd://`. Stop on a mismatch and check the imported tag before testing.

The Service maps REST port 8011 to pod port 18011 and gRPC port 50051 to pod port 50051. Both REST and gRPC clients receive redirects to the workstation listener at `http://127.0.0.1:18011`. If you change it, change the redirect host and port, the pod HTTP port, the [catalog](configure-discovery.md) and the [port forwards](deploy-the-stack.md) together. Loopback is suitable only for a client on that workstation.

| Symptom | Cause | Fix |
| --- | --- | --- |
| Pod status `ErrImageNeverPull` | The node has no image with this tag | Check the image tag on the MicroK8s node and repeat the [import](containerize.md#import-into-microk8s). |
| Claim status `Pending` | No volume provisioned | Check the storage class and available disk space; `microk8s kubectl -n storage-demo describe pvc storage-demo-data` shows the volume events. |
| Logs or port forwarding report `x509: certificate is valid for` followed by the wrong node address | Kubelet certificate does not match the node | Follow the [node-direct connection guidance](deploy-the-stack.md#connect-on-the-microk8s-node); keep certificate verification enabled. |

Continue to [deploy static Discovery](configure-discovery.md) only after the claim, pod and image checks pass.

<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Wrapping Up

Record the result before stopping the instance you own. The **adapter** is the `local-filesystem-service` program from [Build the Adapter Wheel](get-started.md), which implements the Storage API over a local directory. You tested it on one of three paths: the **MicroK8s path** (the adapter in a single-node MicroK8s Kubernetes cluster, set up in [Deploy Storage Service](deploy-storage.md)), the [Docker-only test](containerize.md#test-the-container-without-a-cluster), or the **direct-process path** ([run directly on an isolated machine](get-started.md#optional-run-directly-on-an-isolated-machine)).

**Prompt**

```text
Follow docs/getting_started/developer/wrapping-up.md.
Summarize the results and any skipped checks. Confirm which resources we
created. Show the pause command and verify the claim survives if I choose
to pause.
```

| Evidence | Record |
| --- | --- |
| Source | Checkout revision from `git rev-parse HEAD`. |
| Image | Built and running image IDs from the [image comparison](deploy-storage.md) or the [Docker-only test](containerize.md#test-the-container-without-a-cluster), or direct-process wheel provenance. |
| Route | MicroK8s path, Docker-only test or direct-process path; the Discovery base URL (`http://127.0.0.1:18080`) if used. |
| Store | `file-storage://fileservice`, selected ports and the disposable directory or the `storage-demo-data` persistent volume claim (PVC). |
| Tests | Results of the [file round trip](get-started.md#write-and-read-a-file) and [Test with curl](../connect.md), the pass/fail/skip counts from [Storage conformance](../implement.md) if you ran it, and reasons for skips. |
| Kit | Result of the optional [Kit check](kit-testing.md): visible `Demo` cube, failure details, or `Kit check unverified`. |

## Pause the owned MicroK8s deployment

**Before you begin**

- Confirm that the `storage-demo` namespace and its `storage-service` deployment are the resources you created in this walkthrough. Do not scale an existing deployment owned by another user.
- Use `microk8s kubectl` against the same MicroK8s node as in [Deploy Storage Service](deploy-storage.md).

Pausing scales the adapter to zero replicas. The `storage-demo-data` claim, created by the {download}`Storage manifest <storage.yaml>`, stays bound with its files. [Static Discovery](configure-discovery.md) remains deployed.

1. Stop your client connections with Ctrl+C in their terminals: the two [port-forward processes](deploy-the-stack.md#forward-the-ports-with-kubectl) or the [node-direct listener block](deploy-the-stack.md#connect-on-the-microk8s-node). This closes the client connections but leaves the services and claim running.

2. Scale the adapter to zero replicas:

   ```bash
   # Run in a Bash terminal.
   microk8s kubectl -n storage-demo scale deployment/storage-service --replicas=0
   ```

   Expect `deployment.apps/storage-service scaled`. If the command fails, confirm that `microk8s kubectl` targets the node from [Deploy Storage Service](deploy-storage.md) and that `microk8s kubectl -n storage-demo get deployment storage-service` lists your deployment; do not scale any other deployment.

3. Wait for the adapter pod to terminate:

   ```bash
   # Run in a Bash terminal.
   microk8s kubectl -n storage-demo wait --for=delete pod -l app=storage-service --timeout=120s
   ```

   If the command reports `timed out waiting for the condition`, pod termination is incomplete: inspect the owned pod and node state with `microk8s kubectl -n storage-demo describe pod -l app=storage-service` before calling the pause complete.

4. Verify the paused state:

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     microk8s kubectl -n storage-demo get deployment storage-service \
       -o jsonpath='{.spec.replicas}{"\n"}'
     microk8s kubectl -n storage-demo get pods -l app=storage-service
     # Verify that the same data volume is still bound.
     microk8s kubectl -n storage-demo get pvc storage-demo-data
   )
   ```

   Expect requested replicas `0`, `No resources found in storage-demo namespace.` for the pods, and the claim still `Bound`. Scaling the adapter down does not delete the claim or its files. If the claim is not `Bound`, delete nothing: run `microk8s kubectl -n storage-demo describe pvc storage-demo-data` and read its events.

### Resume the owned deployment

**Before you begin**

- The pause above completed: requested replicas `0` and the `storage-demo-data` claim `Bound`.
- The `storageapi_localfilesystem_service:local` image is still on the MicroK8s node; the manifest's `imagePullPolicy: Never` runs only an image already there.
- You use the same MicroK8s node and `storage-demo` namespace.

To resume this same owned deployment:

1. Scale the adapter back to one replica:

   ```bash
   # Run in a Bash terminal.
   microk8s kubectl -n storage-demo scale deployment/storage-service --replicas=1
   ```

   Expect `deployment.apps/storage-service scaled`. If it fails, use the checks in pause step 2.

2. Wait for the rollout:

   ```bash
   # Run in a Bash terminal.
   microk8s kubectl -n storage-demo rollout status deployment/storage-service
   ```

   Expect `deployment "storage-service" successfully rolled out`. If the pod shows `ErrImageNeverPull`, repeat the [image import](containerize.md#import-into-microk8s).

3. Repeat the image comparison in [Deploy Storage Service](deploy-storage.md). Expect the same `sha256:` image ID as before the pause.
4. Restart the [port forwards](deploy-the-stack.md#forward-the-ports-with-kubectl) or the [node-direct listener block](deploy-the-stack.md#connect-on-the-microk8s-node). Expect lines starting `Forwarding from 127.0.0.1:18011`, `Forwarding from 127.0.0.1:15051` and `Forwarding from 127.0.0.1:18080` for port forwards.
5. Repeat the [strict catalog check](deploy-the-stack.md#verify-the-connection). Expect `true` twice.
6. Repeat the [file round trip](get-started.md#write-and-read-a-file). Expect `PASS five-byte file round trip`.

The deployment is resumed when step 6 passes. Files written before the pause remain at their `file-storage://fileservice/…` addresses on the same claim.

Before removing any resources, [check namespace, release and volume retention](../../../skills/usd-content-workspace-expert/references/deploy-local-development-microk8s-and-ingress.md) and export data you need.

## Stop a Docker or direct-process test

- **Docker-only test:** preserve useful evidence before Ctrl+C in the `docker run --rm` terminal. The container and its temporary files disappear when it stops.
- **Direct-process path:** Ctrl+C stops only that process; the `mktemp -d` data directory remains.

Neither action pauses the MicroK8s deployment. Do not delete retained files, claims or other users' containers as part of this walkthrough.

Next, [test a custom Storage adapter](../implement.md) or [deploy the shared services](../deploy.md).

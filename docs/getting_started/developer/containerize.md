<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Containerize the Storage Adapter

Start from the repository root after [building the wheel](get-started.md). Stop if the wheel build failed or `dist/` contains stale wheels. The [Dockerfile](../../../storage/api/filesystem_example/Dockerfile) starts from `python:3.10-slim`, installs the wheel from `dist/` and runs `local-filesystem-service` as its entrypoint.

**Before you begin**

- [Build the Adapter Wheel](get-started.md) printed `wheel count: 1`.
- The [build tool checks](requirements.md#check-the-build-tools) show a Docker server version, so Docker can reach its daemon.
- The checkout is in a directory Docker can read. With snap Docker, a private snap view of `/tmp` causes `failed to read dockerfile: open Dockerfile: no such file or directory`; see the [build tool checks](requirements.md#check-the-build-tools).

**Prompt**

```text
Follow docs/getting_started/developer/containerize.md.
Build the adapter image from the one fresh wheel. Show its ID and explain
which test path to use before importing or starting it.
```

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  cd storage/api/filesystem_example
  # Install the wheel from dist/ and capture the local image ID.
  docker build -t storageapi_localfilesystem_service:local .
  docker image inspect --format '{{.Id}}' storageapi_localfilesystem_service:local
)
```

Expect a successful build and one `sha256:` image ID. Record it. If the build stops, read the failing build step in the output: fix a Dockerfile read error with the snap Docker note in **Before you begin**, and a wheel install error by [rebuilding one wheel](get-started.md) in a fresh checkout.

Then choose one test path. Building does not require an available cluster.

| If you have | Use |
| --- | --- |
| A dedicated MicroK8s node on this machine | [Import into MicroK8s](#import-into-microk8s), then [Deploy Storage Service](deploy-storage.md). |
| No available node, or only an isolated host | The [Docker-only test](#test-the-container-without-a-cluster). |

## Import into MicroK8s

For the MicroK8s path, complete the [MicroK8s prerequisites](requirements.md#microk8s-prerequisites). Check that Docker and MicroK8s run on the same machine. Stream the image into the node so that the tools do not need to share a temporary archive.

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  # Stream the exact local image to the dedicated MicroK8s node.
  docker save storageapi_localfilesystem_service:local | microk8s images import
)
```

Expect `Pushing OCI images to` for your node with no subsequent failure. If you see `Failed to import images` or `Failed to reach`, stop and check access to the MicroK8s cluster agent, the MicroK8s daemon on the node that receives imported images. Repeat the [MicroK8s prerequisites](requirements.md#microk8s-prerequisites) check before importing again. Confirm the actual image in the [Storage rollout](deploy-storage.md). The deployment uses `imagePullPolicy: Never` so the pod runs the local image. When you change the adapter, rebuild and import a fresh tag and update the deployment to match.

## Test the container without a cluster

If the node is unavailable, you can still test the built adapter and run [Storage conformance](../implement.md) in a Docker container with ports published only on loopback. This test covers the application and its packaged dependencies. It does not exercise Discovery (the catalog service that tells clients where Storage listens; see [Deploy Discovery Service](configure-discovery.md)) or a persistent volume.

**Before you begin**

- You built the image in this page's first block and recorded its ID.
- Nothing you started earlier still uses ports 18011 or 15051: stop a direct adapter process or MicroK8s port forwards with Ctrl+C in their terminals.

1. Check that ports 18011 and 15051 are free and that no Kubernetes workload reserves them as host ports, with the [port checks](requirements.md#reserve-client-ports). Expect no listener on either port.

2. Start the newly built image from any working directory:

   ```bash
   # Run in a Bash terminal.
   # Publish the disposable adapter only to clients on this machine.
   docker run --rm --name workspace-adapter-test \
     -p 127.0.0.1:18011:18011 -p 127.0.0.1:15051:50051 \
     -e REDIRECT_HOST=http://127.0.0.1 -e REDIRECT_PORT=18011 \
     storageapi_localfilesystem_service:local \
     --http-port 18011 filesystem --static-dir /tmp/workspace
   ```

   Wait for both listeners: the log shows `gRPC Server launched on port 50051` and `Uvicorn running on http://0.0.0.0:18011 (Press CTRL+C to quit)`. Leave this terminal open.

   If Docker reports that the container name `is already in use by container`, inspect its ownership before proceeding; do not remove an unrelated container. Choose another unused name and use it in the inspection command too.

3. In another terminal, print the image ID of the running container:

   ```bash
   # Run in a Bash terminal.
   docker inspect --format '{{.Image}}' workspace-adapter-test
   ```

4. Print the image ID of the image you built:

   ```bash
   # Run in a Bash terminal.
   docker image inspect --format '{{.Id}}' storageapi_localfilesystem_service:local
   ```

   The two `sha256:` IDs must match before the first write. A successful HTTP response alone does not prove which store answered.

5. Run the [file round trip](get-started.md#write-and-read-a-file). Expect `PASS five-byte file round trip`.

6. Stop this throwaway instance with Ctrl+C in the `docker run` terminal. Its temporary files disappear when the container exits.

The `docker run` command uses these inputs:

| Input | Type | Value here | Meaning |
| --- | --- | --- | --- |
| `-p 127.0.0.1:18011:18011` | Host IP:host port:container port | Required | Publishes REST on loopback port 18011. |
| `-p 127.0.0.1:15051:50051` | Host IP:host port:container port | Required | Publishes gRPC, which listens on the adapter default port 50051, on loopback port 15051. |
| `REDIRECT_HOST` | URL string, environment variable | `http://127.0.0.1` (adapter default `http://localhost`) | Host in redirect URLs returned to clients. |
| `REDIRECT_PORT` | Integer as a string, environment variable | `18011` (adapter default `8011`) | Port in redirect URLs; must match the published REST port. |
| `--http-port` | Integer CLI argument | `18011` (adapter default `8011`) | REST listener port inside the container. |
| `--static-dir` | Path inside the container | `/tmp/workspace` | Storage directory; removed with the container. |

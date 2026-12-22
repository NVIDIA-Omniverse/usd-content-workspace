<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Local Developer Deployment

Turn the Python filesystem example into a Kubernetes service on a single MicroK8s node. After each adapter change, you can rebuild the image, deploy it and open a small USD scene from the same workstation.

## What you will deploy

![A workstation client (Kit or a test client) uses loopback port forwarding to reach two services on MicroK8s: static Discovery serving its catalog on HTTP port 8080, and the Python Storage adapter serving REST on 8011 and gRPC on 50051, which stores file contents and version history on a persistent volume on local disk.](../images/local-developer-deployment.svg)

The diagram shows these connections:

| Client listener on the workstation | Kubernetes Service and port | Serves |
| --- | --- | --- |
| `127.0.0.1:18080` | `discovery-service:8080` | Static Discovery catalog (HTTP). |
| `127.0.0.1:18011` | `storage-service:8011` | Python Storage adapter, REST. |
| `127.0.0.1:15051` | `storage-service:50051` | Python Storage adapter, gRPC. |

The client asks Discovery where to connect. File transfers go directly to the Python adapter, which keeps content and versions on a local persistent volume. Every service here is a replaceable reference implementation. This example has no authentication. Use a private development cluster and keep port forwarding on loopback.

This uses the same Kubernetes deployment model as [Full Deployment](deploy.md). A container runs behind a Service and a catalog tells clients how to reach it. Here a Python adapter writes to one persistent volume and a Helm chart publishes a static catalog: a fixed list with one entry whose `id`, `name`, `type`, `rest` and `grpc` fields are listed in the [catalog field table](developer/deploy-the-stack.md#verify-the-connection). The Full Deployment instead uses:

| Full Deployment component | Meaning |
| --- | --- |
| Reference Storage Service | The [Rust Storage Service](../../storage/reference/storage-service/) that reads and writes S3 and Azure objects. |
| Auto Discovery | The [Discovery operator](full/discovery.md) that queries annotated Kubernetes Services and publishes a catalog of their API versions and endpoints. |
| Protected ingress | Client-facing routes that require a valid access token, set up in [Ingress Access](full/ingress.md). |

## Before you begin

- Use a dedicated Linux workstation or [set up MicroK8s on WSL 2](https://canonical.com/microk8s/docs/install-wsl2). On WSL 2, run the Linux commands in one distribution with systemd enabled.
- Install the tools in the [requirements table](developer/requirements.md): Git, Bash, Docker, uv with access to Python 3.12, curl, jq, `cmp`, `ss`, Helm 3 and a MicroK8s node with space for a 10 GiB claim.
- Keep client ports 18080, 18011 and 15051 free on loopback. Check them from the environment that runs the client before you write a file.

## Work with your agent

Open the cloned repository. Read each command block with your agent, then compare the output with the expected result on the linked page for that step.

**Prompt**

```text
Follow docs/getting_started/dev-cluster.md from this clone. First show
me the target, revision, dependencies and port checks. For each step,
explain why, show the exact commands, run them on our dedicated test
node and compare the output with the guide. Stop if ownership is unclear,
a port is reserved or the catalog differs. Use disposable data only.
Report the image IDs, volume, endpoints, byte checks, Kit result and
anything you could not verify. Leave the data in place. Skip the optional
kind cluster unless I ask for it.
```

## Deployment steps

Each step links to the page with its commands. A step is done when you see its expected result.

1. [Check the workstation](developer/requirements.md) so you know which checkout and cluster will receive changes. Expect a commit ID, tool versions and one path per tool.
2. [Package the adapter](developer/get-started.md) as a Python wheel, an installable file that contains your adapter and its generated API bindings. Expect one `omniverse_filesystem_storage_service-…-py3-none-any.whl` wheel.
3. [Build the image](developer/containerize.md) from that wheel. Expect one `sha256:` image ID.
4. [Import the image into MicroK8s](developer/containerize.md#import-into-microk8s) so the node can start that exact wheel. Expect `Pushing OCI images to` with no later failure.
5. [Deploy Storage](developer/deploy-storage.md) to give the adapter a persistent directory and an internal network address. Expect the claim `Bound`, the pod `1/1` Ready and the same `sha256:` image ID.
6. [Publish the catalog](developer/configure-discovery.md) so the client can find the adapter. Expect the `discovery-service` Service to list port 8080.
7. [Forward the client ports](developer/deploy-the-stack.md#forward-the-ports-with-kubectl). Expect forwarding messages for ports 18011, 15051 and 18080.
8. [Verify the catalog](developer/deploy-the-stack.md#verify-the-connection) before sending file data. Expect `true` twice.
9. [Test with curl](connect.md) to upload a scene and read it back through the catalog. Expect `PASS Discovery` and `PASS Storage`.
10. Optional: follow [Testing in Kit](developer/kit-testing.md) to open the same scene. Expect a cube named `Demo`.
11. Optional: [test the core on kind](full/lab.md) in a separate terminal to try the reference Storage Service, Auto Discovery and Metadata. Skip this step if you only need the filesystem adapter.
12. [Record the results](developer/wrapping-up.md) in the evidence table.
13. [Pause the adapter](developer/wrapping-up.md#pause-the-owned-microk8s-deployment) while retaining the volume for your next iteration. Expect requested replicas `0` and the claim still `Bound`.

**Expected report.** The built image matches the running image, the claim is `Bound`, the pod is Ready and the catalog names the intended loopback listeners. Record the five-byte and 30-byte comparisons separately from the Kit result. Mark unavailable checks as unverified and include the first failed command, error and next step.

### If a step fails

| Step | Symptom | Recovery |
| --- | --- | --- |
| 1 | A tool is missing or Docker cannot reach its daemon. | Restore that prerequisite before building; see [Check the build tools](developer/requirements.md#check-the-build-tools). |
| 2 | The build fails or more than one wheel exists. | Stop on a failed build. For several wheels, rebuild in a fresh checkout. |
| 3 | `failed to read dockerfile: open Dockerfile: no such file or directory` | With snap Docker, keep the checkout under a directory Docker can read, such as your home directory. |
| 4 | `Failed to import images` or `Failed to reach` | Check cluster agent access, then repeat the import. |
| 5 | `ErrImageNeverPull`, a pending claim or `AlreadyExists` | Check the image tag on the node, the storage class and disk space, or resource ownership; see [Deploy Storage Service](developer/deploy-storage.md). |
| 6 | The Helm command fails or the Service lacks port 8080. | Confirm that step 5 passed in the `storage-demo` namespace, then repeat the Helm command from [Deploy Discovery Service](developer/configure-discovery.md). |
| 7 | `address already in use` or `x509: certificate is valid for` | Repeat the [port checks](developer/requirements.md#reserve-client-ports), or use the [node-direct method](developer/deploy-the-stack.md#connect-on-the-microk8s-node) for a kubelet certificate mismatch. |
| 8 | `false` or an empty reply | Compare the catalog with the [chart values](developer/configure-discovery.md) before writing anything. |
| 9 | `PASS Discovery` or `PASS Storage` is missing. | Follow the recovery table in [Test with curl](connect.md#if-the-test-fails). |
| 10 | The scene fails to open in Kit. | Check the Discovery address in the Content Browser; omit the `/api/v1/services` suffix. |
| 13 | The pause times out. | Inspect the owned pod and node state before calling the pause complete. |

If you only need to test packaging, use the [Docker-only check](developer/containerize.md#test-the-container-without-a-cluster) and [Storage conformance](implement.md). Record the cluster, persistent volume and Kit checks separately.

```{toctree}
:hidden:
:titlesonly:
:maxdepth: 1

developer/requirements
developer/get-started
developer/containerize
developer/deploy-storage
developer/configure-discovery
developer/deploy-the-stack
connect
developer/kit-testing
full/lab
developer/wrapping-up
```

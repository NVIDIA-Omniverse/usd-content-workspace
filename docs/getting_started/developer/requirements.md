<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Requirements

Check the workstation before you build. The Git revision connects your Python wheel, container image, Discovery chart and test results to one source snapshot. Keep it with the image ID so another developer can reproduce the run.

| Task | Requirements |
| --- | --- |
| Package and test the adapter | Linux, Git, Bash, Docker, uv with access to Python 3.12, curl, jq, `cmp` (diffutils), coreutils and `ss` (iproute2). |
| Deploy on one node | A dedicated MicroK8s node, DNS, hostpath storage, space for a 10 GiB claim, Helm 3 and access to import images. For WSL 2, follow [Canonical’s setup](https://canonical.com/microk8s/docs/install-wsl2). |
| Forward directly from the node | `socat` for the optional [node-direct method](deploy-the-stack.md#connect-on-the-microk8s-node). |
| Inspect the USD scene (optional) | A Storage-enabled [Kit 110.4 or later application](kit-testing.md#open-the-stage-in-kit). |

**Prompt**

```text
Run the read-only checks in docs/getting_started/developer/requirements.md.
Show me why each check matters. Report the Git revision, Docker host,
tool versions, MicroK8s node, storage class, namespace and port conflicts.
Stop before installing tools, enabling add-ons or creating resources.
```

## Check the build tools

From the clone root, check the revision and tools before packaging the adapter.

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  # Tie the wheel and image to this clone.
  git rev-parse HEAD
  uv --version
  docker version
  curl --version
  jq --version
  # Check each executable so a missing tool fails the block.
  for tool in bash cmp ss mktemp wc tr; do command -v "$tool"; done
)
```

Expect a commit ID, version information including the Docker server, and one path per tool. If a command is missing or Docker cannot reach its daemon, restore that prerequisite before building. With snap Docker, keep your checkout under a directory Docker can read, such as your home directory. A private snap view of `/tmp` can cause `failed to read dockerfile: open Dockerfile: no such file or directory` even when the file exists.

## MicroK8s prerequisites

[Set up MicroK8s](../../../skills/usd-content-workspace-expert/references/deploy-local-development-microk8s-and-ingress.md) if needed. Use `microk8s kubectl` for every Kubernetes command in this walkthrough. These commands target the local MicroK8s installation; a bare `kubectl` or Helm invocation without the supplied kubeconfig can target another cluster. Confirm that this is your dedicated test node before changing it. On a shared cluster, obtain its owner's approval before enabling add-ons.

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  # Inspect this node and its storage before reserving a namespace.
  helm version --short
  microk8s status --wait-ready
  microk8s kubectl get nodes
  microk8s kubectl get storageclass
  microk8s kubectl -n kube-system get pods -l k8s-app=kube-dns
  microk8s kubectl get namespace storage-demo --ignore-not-found
)
```

Expect one Ready node, the `microk8s-hostpath` class, a Ready DNS pod and no `storage-demo` namespace. If DNS or hostpath storage is missing on your dedicated node, run `microk8s enable dns hostpath-storage`, then repeat these checks. If the namespace already exists, stop: inspect ownership and choose an unused namespace, updating every command and values reference consistently. Do not apply manifests over an existing deployment.

## Reserve client ports

Reserve loopback ports 18080, 18011 and 15051. Check listeners and, when MicroK8s is installed, Kubernetes host-port reservations:

```bash
# Run in a Bash terminal.
# Detect host processes already listening on the proposed client ports.
ss -ltn '( sport = :18080 or sport = :18011 or sport = :15051 )'
```

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  # Kubernetes can route a host port even when ss reports no listener.
  microk8s kubectl get pods --all-namespaces -o json | jq -r '
    .items[] | select(any(.spec.containers[]?.ports[]?;
      .hostPort == 18080 or .hostPort == 18011 or .hostPort == 15051)) |
    [.metadata.namespace, .metadata.name] | @tsv'
)
```

Expect only the `ss` header and no listed pods. A listening socket alone does not rule out host-port routing to another workload. If either check reports a conflict, stop and choose unused client ports; do not stop another deployment. If Kubernetes is unavailable and may reserve these ports, use a different isolated host for the [Docker-only test](containerize.md#test-the-container-without-a-cluster).

| Connection | Client port | MicroK8s Service → pod port |
| --- | --- | --- |
| Storage REST and redirected data | `18011` | `8011` → `18011` |
| Storage gRPC | `15051` | `50051` → `50051` |
| Discovery HTTP | `18080` | `8080` → `8080` |

Keep Storage HTTP/redirect ports, published mappings and the Discovery catalog synchronized if you change them. Both REST and gRPC clients follow redirect URLs; those URLs must identify the same writable test store. Repeat the [strict catalog check](deploy-the-stack.md#verify-the-connection) before writes on the MicroK8s path. The Docker path requires the [matching image IDs](containerize.md#test-the-container-without-a-cluster) instead.

<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Connect the MicroK8s Services

Before you begin, check that [Storage](deploy-storage.md) and [Discovery](configure-discovery.md) are ready. Complete the [port conflict checks](requirements.md#reserve-client-ports) and choose one connection method:

| Method | Use when | Needs |
| --- | --- | --- |
| [kubectl port-forward method](#forward-the-ports-with-kubectl) | The Kubernetes API server can connect to the kubelet. | `microk8s kubectl` only. |
| [Node-direct method](#connect-on-the-microk8s-node) | You work on the MicroK8s node itself and it can reach the Service cluster IPs. | `socat`, a command-line relay that copies TCP traffic between a local listener and a remote address. |

**Prompt**

```text
Follow docs/getting_started/developer/deploy-the-stack.md.
Show me the two forwarding commands and where to run them. Verify every
catalog field and the fileobject capability. Stop before writing on any
mismatch.
```

| Client listener | Service destination | Pod destination |
| --- | --- | --- |
| `127.0.0.1:18011` | `storage-service:8011` | REST `18011` |
| `127.0.0.1:15051` | `storage-service:50051` | gRPC `50051` |
| `127.0.0.1:18080` | `discovery-service:8080` | HTTP `8080` |

## Forward the ports with kubectl

Use the kubectl port-forward method when the Kubernetes API server can connect to the kubelet. Run each port forward in a separate terminal and leave both running while you test.

1. In the first terminal, forward the Storage REST and gRPC listeners together:

   ```bash
   # Run in a Bash terminal.
   microk8s kubectl -n storage-demo port-forward service/storage-service 18011:8011 15051:50051
   ```

   Expect lines starting `Forwarding from 127.0.0.1:18011` and `Forwarding from 127.0.0.1:15051`.

2. In a second terminal, forward Discovery:

   ```bash
   # Run in a Bash terminal.
   microk8s kubectl -n storage-demo port-forward service/discovery-service 18080:8080
   ```

   Expect a line starting `Forwarding from 127.0.0.1:18080`.

If a forward exits or reports `unable to listen on any of the requested ports` or `address already in use`, repeat the [port checks](requirements.md#reserve-client-ports) before proceeding.

## Connect on the MicroK8s node

If a port forward reports `x509: certificate is valid for` followed by the wrong node address, ask your cluster administrator to fix the kubelet certificate. Keep certificate verification enabled. On a Linux node that can reach the cluster IPs directly, you can also use `socat` to forward the Service ports to loopback.

**Before you begin**

- Stop any existing port forwards with Ctrl+C.
- Open a Bash terminal on the MicroK8s node with `socat` and `curl` installed.

1. Probe both Services directly from the node:

   ```bash
   # Run in a Bash terminal.
   (
     set -eu
     # Resolve both internal Service IPs on the selected node.
     storage_ip=$(microk8s kubectl -n storage-demo get svc storage-service -o jsonpath='{.spec.clusterIP}')
     discovery_ip=$(microk8s kubectl -n storage-demo get svc discovery-service -o jsonpath='{.spec.clusterIP}')
     curl -fsS --max-time 5 "http://$discovery_ip:8080/api/v1/services"
     curl -fsS --max-time 5 "http://$storage_ip:8011/v1beta/capabilities/services"
   )
   ```

   Expect two JSON documents: the catalog with `"schema-version": 1`, then the capabilities list with `fileobject`. Continue only if both print.

2. Start the three listeners and leave the terminal open until you finish testing:

   ```bash
   # Run in a Bash terminal.
   (
     set -eu
     storage_ip=$(microk8s kubectl -n storage-demo get svc storage-service -o jsonpath='{.spec.clusterIP}')
     discovery_ip=$(microk8s kubectl -n storage-demo get svc discovery-service -o jsonpath='{.spec.clusterIP}')
     # Stop only listeners created in this shell when one exits.
     listeners=()
     trap 'for pid in "${listeners[@]}"; do kill "$pid" 2>/dev/null || true; done' EXIT
     for pair in 18011:8011 15051:50051 18080:8080; do
       port=${pair#*:}
       ip=$storage_ip
       if [ "$port" = 8080 ]; then ip=$discovery_ip; fi
       socat "TCP4-LISTEN:${pair%:*},bind=127.0.0.1,reuseaddr,fork" "TCP4:$ip:$port" &
       listeners+=("$!")
     done
     wait -n
   )
   ```

   Expect no output while the listeners run; the block keeps the terminal busy. If the block returns to the prompt, a listener exited: repeat the [port checks](requirements.md#reserve-client-ports). Press Ctrl+C to stop the three listeners.

| Symptom | Cause | Fix |
| --- | --- | --- |
| A probe prints `curl: (28) Connection timed out after` | This node cannot reach the cluster IPs | Do not use the node-direct method. Stop dependent cluster tests and restore the [kubectl port-forward method](#forward-the-ports-with-kubectl). |
| `The connection to the server` … `was refused - did you specify the right host or port?`, or the node is interrupted | The Kubernetes API server is not ready | Restore node and API readiness first. Meanwhile, you can use the [Docker-only test](containerize.md#test-the-container-without-a-cluster) on an isolated host; it covers neither Discovery nor the PVC. |
| `x509: certificate is valid for` followed by the wrong node address | Kubelet TLS certificate mismatch | Repair the certificate or use the working node-direct method. Do not disable TLS verification. |

## Verify the connection

**Before you begin**

- The two kubectl port forwards, or the node-direct listener block, are still running.
- You are in another terminal on the workstation with `curl` and `jq` installed.

Resolve Storage through the catalog and query the advertised endpoint.

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  # Reject a catalog for another adapter before following its address.
  catalog=$(curl -fsS http://127.0.0.1:18080/api/v1/services)
  printf '%s' "$catalog" | jq -se '
    length == 1 and (.[0] |
    ."schema-version" == 1 and (.services | length) == 1 and
    (.services[0] | .id == "storage-service-01" and .type == "storage" and .name == "Filesystem example"
      and .rest == "http://127.0.0.1:18011/" and .grpc == "http://127.0.0.1:15051/"))'
  storage=$(printf '%s' "$catalog" | jq -er '.services[0].rest')
  # Require the file API on the selected endpoint.
  curl -fsS "${storage%/}/v1beta/capabilities/services" |
    jq -se 'length == 1 and any(.[0].services[]; .service_name == "fileobject" and (.service_versions | index("v1beta") != null))'
)
```

Expect `true` twice, first for the exact catalog and then for the `fileobject` capability at v1beta. The **fileobject capability** is the adapter's entry for the FileObject API, which reads and writes file contents; the file round trip needs it. Stop on `false` or an empty reply. Check for a conflicting host port, even if the listener started successfully. Compare the catalog with the [chart values](configure-discovery.md) before writing anything. Only after the check passes, repeat the [write and read check](get-started.md#write-and-read-a-file) against the pod. Continue to [Test with curl](../connect.md) to upload and read back a USD scene.

If a request prints `curl: (7) Failed to connect to 127.0.0.1 port` followed by 18080 or 18011, that forward or listener is not running; restart it with the [kubectl port-forward method](#forward-the-ports-with-kubectl) or the [node-direct method](#connect-on-the-microk8s-node).

The catalog (`GET /api/v1/services` on Discovery) has these fields:

| Field | Type | Required here | Expected value and purpose |
| --- | --- | --- | --- |
| `schema-version` | Integer | Yes | `1` selects the static catalog format. |
| `services` | Array | Yes | One entry identifies the local adapter by name and type. |
| `services[].id` | String | Yes | `storage-service-01`. |
| `services[].name` | String | Yes | `Filesystem example`. |
| `services[].type` | String | Yes | `storage`. |
| `services[].rest` | URL string | Yes | `http://127.0.0.1:18011/`. |
| `services[].grpc` | URL string | Yes | `http://127.0.0.1:15051/`. |

The capabilities response (`GET /v1beta/capabilities/services` on Storage) has these fields, from the [capabilities OpenAPI specification](../../../storage/api/openapi/capabilities/v1beta/capabilities-api.yaml):

| Field | Type | Required | Expected value and purpose |
| --- | --- | --- | --- |
| `services` | Array of objects | Yes | APIs that this Storage server implements. |
| `services[].service_name` | String | Yes | API name; the check requires `fileobject`. |
| `services[].service_versions` | Array of strings | Yes | Supported versions of that API; the check requires `v1beta`. |

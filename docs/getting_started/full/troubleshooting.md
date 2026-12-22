<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Troubleshooting

Collect the failing command, source revision, tool versions, service name and first error. Remove tokens, signed URLs and connection strings. Retry the failed check after correcting the cause. Keep dependent checks marked blocked until it passes.

## Build and load images

| Symptom | Check | Recovery |
| --- | --- | --- |
| `failed to read dockerfile: open Dockerfile: no such file or directory` | Current directory and Docker's view of the checkout | Use a fresh checkout accessible to Docker. A snap installation can have its own view of `/tmp`. Use the [build contexts](build.md#build-the-rest-of-the-workspace). |
| `No space left on device` | Docker data volume and build caches | Choose a larger build host or build targets sequentially. Preserve other users' images and caches. |
| `ImagePullBackOff` | Repository, tag, platform, pull credentials and registry reachability | Compare the workload to the [image overrides](build.md#move-images-to-a-shared-cluster). Correct the owning release. |
| `ErrImageNeverPull` | Local node image inventory | Load the exact tag into the target cluster. Recheck the image ID after rollout. |

## Connect to Kubernetes

Before running these read-only checks, verify the intended kubeconfig in [Requirements](requirements.md). Use the namespace for your deployment. The example uses the shared guide's namespace.

```bash
# Run in a Bash terminal.
kubectl config current-context
helm list -n storage-apis
kubectl -n storage-apis get pods,svc,pvc
kubectl -n storage-apis get events --sort-by=.metadata.creationTimestamp
```

Expect the selected context, installed releases, ready endpoints and bound claims where applicable. For `Forbidden`, request the missing namespaced permission. For `Pending`, inspect the scheduling or volume event. For `CrashLoopBackOff`, inspect the affected container's previous logs privately and compare its configuration with the checked-out chart. For `x509: certificate is valid for` followed by the wrong node address, have the cluster administrator correct the certificate. Keep TLS validation enabled.

## Check a request

| Response | First check | Retest |
| --- | --- | --- |
| `401 Unauthorized` | Issuer, audience, expiration and client scope against [Authentication](authentication.md) | A fresh valid token reaches the catalog. An anonymous request still fails. |
| `403 Forbidden` or `PERMISSION_DENIED` | Principal ID, exact path and action against [Permissions](permissions.md) | Compare allowed and denied identities on the same resource. |
| `UNIMPLEMENTED` | Service name and contract version against the [component map](../../overview/components.md) | Call only a version the service advertises. Record unsupported versions. |
| `404 Not Found` | URL prefix, catalog version and encoded address | Compare the internal [Discovery catalog](discovery.md) with the client-facing route. |

For `401` and `403` log lines, safe token checks and fixes per cause, use the [401 and 403 runbook](../../../skills/usd-content-workspace-expert/references/operate-runbooks.md#recover-from-401-and-403-responses).

If the API succeeds but the client fails, [test with curl](test-with-curl.md) from the same workstation. Record the last successful operation and the first different response.

<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Wrapping Up

Use this checklist after [integration testing](integration-tests.md). Decide whether to keep a private test deployment available or retire its resources.

## Before you begin

Select the [test kubeconfig](requirements.md#select-a-test-cluster) used for installation. Identify who owns the namespace, buckets, certificates, databases and queues. Use a client with read access to Helm releases and Kubernetes workloads.

```bash
# Run in a Bash terminal.
kubectl config current-context
helm list -n storage-apis
kubectl -n storage-apis get deployments,pvc,service,httpproxy
kubectl -n storage-apis get pods -o json |
  jq -r '.items[] | .metadata.name as $pod | .status.containerStatuses[]? | [$pod,.name,.imageID] | @tsv'
```

Expect the selected context, only the intended releases and an image ID for every running container. Stop if the context or owner differs. For `Forbidden` or a missing resource type, check [cluster access](troubleshooting.md#connect-to-kubernetes) and the installed Contour resources. Contour is the ingress controller from [Ingress Access](ingress.md); `httpproxy` is its route resource type, HTTPProxy.

## Hand off the installation

Record these fields in a private run report.

| Field | Type | Required | Contents |
| --- | --- | --- | --- |
| Revision | Git ID string | Yes | Workspace revision. If you installed [Live Edit](live-edit.md), also the revision of its [ovlive](https://github.com/NVIDIA-Omniverse/ovlive) companion source. |
| Inventory | List | Yes | Release name, chart version, image digest and API versions per service. |
| Connection | HTTPS URL and resource URI | If sharing | Discovery base and a disposable test stage. |
| Sign-in | Authentication method | If sharing | Explain how clients obtain a token. Exclude token values, private keys and client secrets. |
| Result | Status per workflow | Yes | Passed, failed, blocked or not selected, with observed counts and skip reasons. |
| Ownership | Names and retention dates | Yes | Responsible operator, test-data lifetime and backup location. |

Give client developers the [Test with curl](test-with-curl.md) instructions. Keep credentials in the secret manager. Before opening access, require the writer, reader and ungranted checks in [Compare two identities](integration-tests.md#compare-two-identities) to pass. Confirm that your backup and restore process covers objects, metadata, policies and any persistent queues or session data. If a required check is blocked, keep the installation private.

## Retire a test deployment

Before you begin, the namespace owner must have approved retirement, and the run report from [Hand off the installation](#hand-off-the-installation) must be recorded. Use the same kubeconfig context as in [Before you begin](#before-you-begin).

1. Stop new client writes.
2. Drain pending notification and preview work. Expect no pending messages on the test queues.
3. If a backlog remains, follow the [queue recovery guide](../../../skills/usd-content-workspace-expert/references/operate-notifications.md). If none remains, continue.
4. Export test content you need to keep. Expect the exported copy to open from its backup location. If a backup cannot be read, stop and keep the deployment.
5. Review the volume retention policy for each PersistentVolumeClaim (`pvc`) listed by the inventory commands. Record keep or delete for each claim in the run report.
6. From `helm list -n storage-apis`, write down only the releases created for this test.
7. Remove owned releases one at a time in reverse dependency order, starting with clients and workers. Preserve shared ingress, buckets, databases, credentials and any retained claims.

   ```bash
   # Run in a Bash terminal. Set RELEASE to one name from the step 6 list.
   helm uninstall "${RELEASE:?Set RELEASE to a release from step 6}" -n storage-apis
   ```

   Expect the release to be absent from `helm list -n storage-apis`. If Helm reports an error, keep the remaining releases and check [cluster access](troubleshooting.md#connect-to-kubernetes).
8. Repeat the inventory commands in [Before you begin](#before-you-begin). Confirm retired releases are absent and the retired routes no longer serve content.

If a route still accepts requests, verify the owning HTTPProxy and DNS target before removing any other resources. Record what remains and who owns it.

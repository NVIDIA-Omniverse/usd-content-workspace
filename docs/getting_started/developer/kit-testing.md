<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(open-the-test-scene-in-kit-optional)=
# Testing in Kit

[Test with curl](../connect.md) first. Keep the MicroK8s connections (port forwards or node-direct listeners from [Connect the MicroK8s Services](deploy-the-stack.md)) running and copy the address printed after `PASS Storage`. Use this optional check to see how the scene looks in your application.

| Term | Meaning on this page |
| --- | --- |
| MicroK8s | The single-node Kubernetes distribution that runs the adapter and static Discovery, as set up in [Deploy Storage Service](deploy-storage.md). |
| Adapter | The `local-filesystem-service` program from [Build the Adapter Wheel](get-started.md), which implements the Storage API over a local directory. |
| Scene | The `.usda` file that the curl check uploaded. It defines one cube named `Demo`. Kit opens it as its USD (Universal Scene Description) stage. |
| Discovery base URL | `http://127.0.0.1:18080`, the forwarded [static Discovery](configure-discovery.md) port, without a path. Kit looks up the catalog under this URL; the static chart serves it at `/api/v1/services`. |
| v1 catalog | The `/api/v1/services` response (`schema-version` 1) that the static Discovery chart serves; see the [catalog fields](deploy-the-stack.md#verify-the-connection). |
| Storage-enabled Kit application | An application built on the Omniverse Kit SDK whose **Content Browser** lists **Omniverse Storage**. |

**Prompt**

```text
Use the scene address printed by the MicroK8s curl check. Show me how to
add the Discovery base URL in the Kit Content Browser and open the scene. Report whether
the Demo cube is visible, separately from the byte comparison.
```

## Open the stage in Kit

**Before you begin**

- [Test with curl](../connect.md) printed `PASS Discovery` and `PASS Storage`, and you copied the `file-storage://fileservice/…usda` address.
- Both [MicroK8s connections](deploy-the-stack.md) still run, as port forwards or node-direct listeners: ports 18011 and 15051 for Storage and port 18080 for static Discovery.
- You use a Storage-enabled Kit 110.4 or later application. The Kit SDK is available on NGC, NVIDIA's online software catalog ([NGC catalog user guide](https://docs.nvidia.com/ngc/latest/ngc-catalog-user-guide.html)), for [Linux](https://catalog.ngc.nvidia.com/orgs/nvidia/teams/omniverse/resources/kit-sdk-linux) and [Windows](https://catalog.ngc.nvidia.com/orgs/nvidia/teams/omniverse/resources/kit-sdk-windows).

The screenshots are in [Kit’s illustrated connection instructions](https://docs.omniverse.nvidia.com/ovstorage/ovstorage-guide/1.3.0/dev-journey/local-deployment/kit-testing.html#route-a-kit-110-2-and-later). That guide's Route A covers Kit 110.2 and later, so it applies to the Kit 110.4 or later application required here. Its Route B is for Kit 109 through 110.1 and does not apply.

1. Open the **Content Browser** in Kit. It lists **Omniverse Storage**.
2. Expand **Omniverse Storage**. The **Add Omniverse Storage** entry appears under it.
3. Select **Add Omniverse Storage**. A dialog opens with an address field and an optional display name.
4. Enter `http://127.0.0.1:18080` as the Discovery base URL. The address field shows that URL without a path.
5. Select **Add**. The new connection appears under **Omniverse Storage**.
6. Choose **File > Open**. A file dialog opens.
7. Open the complete `file-storage://fileservice/…usda` address printed by the curl check.

The check passes when you see a cube named `Demo`. If it looks like a dot, select `Demo` in the **Stage** panel and frame the selection in the viewport. If Kit is unavailable, retain the curl result and mark the optional Kit check as unverified.

| Symptom | Cause | Fix |
| --- | --- | --- |
| The Content Browser has no **Omniverse Storage** entry, or it cannot add the connection | The application is not Storage-enabled, or it is older than Kit 110.4, the minimum in [Requirements](requirements.md). The linked guide's Route B notes that Kit 109 through 110.1 cannot add a connection without authentication from the Content Browser. | Use a Storage-enabled Kit 110.4 or later application. |
| The connection is not added, or the scene fails to open | Wrong Discovery base URL, a stopped connection, or a client that does not read the v1 catalog | Check the Discovery base URL in the Content Browser and omit the `/api/v1/services` suffix. Repeat the [strict catalog check](deploy-the-stack.md#verify-the-connection); it must print `true` twice. Confirm the client supports the v1 catalog and follow the [client troubleshooting steps](../../../skills/usd-content-workspace-expert/references/use-usd-workflows.md). |
| The strict catalog check prints `false` | The catalog values differ from the forwarded ports | Compare `discovery-values.yaml` with the [client listener table](deploy-the-stack.md) and repeat the Helm command in [Deploy Discovery Service](configure-discovery.md). |
| curl prints `curl: (7) Failed to connect to 127.0.0.1 port` followed by 18080 or 18011 | That port forward or listener stopped | Restart it with the [port forward method](deploy-the-stack.md#forward-the-ports-with-kubectl) or the [node-direct method](deploy-the-stack.md#connect-on-the-microk8s-node). |
| A file written after you connected is not listed | The adapter sends no change notifications | Right-click the folder and choose **Refresh**. |

Next, [wrap up the MicroK8s deployment](wrapping-up.md) or try the reference services in the [kind lab](../full/lab.md), a temporary Kubernetes IN Docker cluster, in a separate terminal.

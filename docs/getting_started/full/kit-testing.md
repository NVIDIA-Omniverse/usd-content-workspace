<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(testing-with-kit)=
# Testing in Kit

Verify that an application outside Kubernetes can resolve, edit and reopen a USD (Universal Scene Description) stage through the deployed APIs. A *Storage-enabled Kit application* is an NVIDIA Omniverse Kit application whose **Content Browser** shows an **Omniverse Storage** entry, so it can connect to a Discovery base URL: the external HTTPS address of the [Auto Discovery operator](discovery.md), without a catalog path.

## Before you begin

[Test with curl](test-with-curl.md) to verify the external catalog and file access. Then run the [Storage access test](integration-tests.md#compare-two-identities) to create the scene for Kit. Use a workstation with a Storage-enabled Kit 110.4 or later application. You need two independent client sessions, trusted TLS certificates and the writer and reader identities. If Kit is unavailable, mark this check **unverified** and retain the API results separately.

| Input | Type | Required | Meaning |
| --- | --- | --- | --- |
| `DISCOVERY_URL` | HTTPS URL | Yes | External Discovery base URL, without the `/api/v2beta/services` catalog path. |
| Stage address | Resource URI | Yes | The unencoded `.usda` address printed by the access test. |

## Open a stage

Use a Storage-enabled Kit 110.4 or later application. The Kit SDK is available on NGC, NVIDIA's online software catalog ([NGC catalog user guide](https://docs.nvidia.com/ngc/latest/ngc-catalog-user-guide.html)), for [Linux](https://catalog.ngc.nvidia.com/orgs/nvidia/teams/omniverse/resources/kit-sdk-linux) and [Windows](https://catalog.ngc.nvidia.com/orgs/nvidia/teams/omniverse/resources/kit-sdk-windows).

Check the sign-in configuration from a terminal on the workstation.

```bash
# Run in a Bash terminal.
curl -fsS "${DISCOVERY_URL:?Set the external Discovery base URL}/api/v1/auth-config"
```

Expect your provider and browser registration. If curl prints `curl: (22) The requested URL returned error: 401`, check the [bootstrap route](ingress.md#check-sign-in-bootstrap-and-enforcement). `curl: (22) The requested URL returned error: 404` means the Auto Discovery operator has no authentication bootstrap configured. Keep the returned settings private.

| auth-config field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `openid_configuration` | URL string | Yes | OpenID provider metadata URL. |
| `clients` | Object | Yes | Client registrations keyed by client name, such as `default`, `client_library` and `navigator`. |
| `clients.<name>.client_id` | String | Yes | Application ID that the client signs in with. |
| `clients.<name>.scope` | String | Yes | Space-separated scopes the client requests. |

See [Kit’s illustrated connection instructions](https://docs.omniverse.nvidia.com/ovstorage/ovstorage-guide/1.3.0/dev-journey/local-deployment/kit-testing.html#route-a-kit-110-2-and-later) and the [Kit file picker](https://docs.omniverse.nvidia.com/kit/docs/omni.kit.window.filepicker/3.0.19/Architecture.html) documentation for screenshots.

1. In the **Content Browser**, expand **Omniverse Storage**. Expect the **Add Omniverse Storage** entry under it.
2. Select **Add Omniverse Storage**. Expect a dialog with an address field and an optional display name.
3. Enter your HTTPS Discovery base URL. Expect the address field to show it without a catalog path.
4. Select **Add**. Expect a sign-in prompt. If none appears, repeat the auth-config check at the start of [Open a stage](#open-a-stage).
5. Sign in with the writer identity. Expect the Storage folders to appear under **Omniverse Storage**. If sign-in fails, compare the browser client registration and its redirect URI with [Register the API and Its Clients](authentication.md#register-the-api-and-its-clients).
6. Choose **File > Open**. Expect a file dialog.
7. Paste the stage address and open it. Expect a cube named `Demo`. If it looks like a dot, select `Demo` in the **Stage** panel and frame the selection in the viewport.
8. Change the cube's size to a new value. Expect the viewport to show the new size.
9. Save the stage. Expect the save to complete without an access error. If the save is denied, check that the writer has `storage-service:write` on the stage's folder in [permission enforcement](permissions.md#enable-storage-enforcement).

## Verify persistence and denial

Start only after the writer's save in [Open a stage](#open-a-stage) completed without an access error.

1. In a second Kit session, add the same Discovery base URL. Expect a sign-in prompt. If none appears, repeat the auth-config check in [Open a stage](#open-a-stage).
2. Sign in as the reader. Expect the Storage folders to appear. If sign-in fails, compare the browser client registration with [Register the API and Its Clients](authentication.md#register-the-api-and-its-clients).
3. Open the same stage. Expect the cube at the size the writer saved.
4. Change the size in the reader session. Expect the viewport to show the new size.
5. Try to save in the reader session. Expect a denial; the [Storage access test](integration-tests.md#compare-two-identities) checks the same replacement at the API, where it returns `403`.
6. Reopen the persisted stage as the writer. Expect the writer's size, not the reader's.

| Symptom | Cause | Fix |
| --- | --- | --- |
| The stage does not open. | Wrong Discovery base URL, or the client does not support the catalog version. | Check the Discovery base URL in the Content Browser and the client's supported catalog versions in [Kit workflows](../../../skills/usd-content-workspace-expert/references/use-usd-workflows.md). |
| The asset opens with missing layers. | The identity cannot read a referenced layer, another USD file that the stage pulls in by reference or as a sublayer. | Check each referenced address with the same identity. |
| The reader's save succeeds. | Storage does not enforce policies. | Stop sharing and review [permission enforcement](permissions.md#enable-storage-enforcement). |

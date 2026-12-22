<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Overview

Omniverse Content Services lets applications create and open USD stages across storage systems. USD (Universal Scene Description) is the scene format; a stage is one opened USD scene, which can be composed from several layer files. An artist can save a scene to a shared bucket. A simulation engineer can find it by its thumbnail, open it in a simulation and subscribe to updates so they know when the artist publishes a new version.

> To explore the APIs, build services from source, or customize your deployment, start with the [usd-content-workspace repository](https://github.com/NVIDIA-Omniverse/usd-content-workspace).
>
> If you only need deployment instructions, the [standalone deployment guide](https://docs.omniverse.nvidia.com/ovstorage/ovstorage-guide/latest/index.html) is still available. We plan to deprecate that guide in favor of the documentation in this repository.

## How an application opens a file

This example assumes a [Full Deployment](../getting_started/deploy.md) with sign-in, permissions and the optional content services enabled.

| Term | Meaning on this page |
| --- | --- |
| **ovstorage** | Client library and CLI that applications use to reach a deployment. |
| **Contour ingress** | Contour is the Kubernetes ingress controller in front of the services; its HTTPProxy routes send protected requests through Envoy. See [Authentication terms](../getting_started/full/authentication.md). |
| **Envoy auth extension** | Service that Envoy calls to validate the access token before forwarding a protected request. |
| **Discovery** | Service that returns the catalog of available services, endpoints and API versions, plus the OpenID Connect sign-in settings. See [Discovery Service](../getting_started/full/discovery.md). |
| **OpenID Connect** | Sign-in protocol between the application and your identity provider. Discovery publishes the provider's metadata URL and client registrations at `/api/v1/auth-config`. See [Check Sign-In Bootstrap and Enforcement](../getting_started/full/ingress.md#check-sign-in-bootstrap-and-enforcement). |
| **Presigned URL** | Time-limited backend URL that the Storage Service signs, an S3 presigned URL or an Azure Blob SAS URL. It stays valid for the chart's `presignedExpiration` setting, `24h` by default. |

1. The application uses [**ovstorage**](https://github.com/NVIDIA-Omniverse/ovstorage) to read the OpenID Connect sign-in settings from **Discovery**.
2. The application directs the user to the identity provider, which returns an access token after sign-in.
3. The application sends its catalog request with the token through **Contour ingress**.
4. The **Envoy auth extension** validates the token.
5. **Discovery** returns the available services, endpoints and API versions.
6. The application sends the file address and token to the **Storage Service**.
7. The **Storage Service** asks the **Permission Service** whether the caller can read the file.
8. The **Storage Service** returns the file.

In step 7, when policies need user and group details, the **User Info Service** supplies them. In step 8, the response takes one of two forms:

| Form | When the Storage Service uses it | What the application does |
| --- | --- | --- |
| File contents in the gRPC or REST response | Objects smaller than the backend's `readRedirectSize`, `256KiB` by default for S3 and Azure Blob. A REST caller can ask for this form with `download_preference=body`. | Reads the bytes from the response. |
| Presigned URL | Objects of at least `readRedirectSize`. A REST caller can ask for this form with `download_preference=redirect`. | Downloads the file directly from the backend before the URL expires. |

`download_preference` is a preference: when a REST request leaves it unset, the server chooses the form. Sources: the `download_preference` parameter in the [fileobject v1beta OpenAPI](../../storage/api/openapi/fileobject/v1beta/fileobject-api.yaml) and the `readRedirectSize` and `presignedExpiration` settings in the [Storage chart values](../../storage/reference/storage-service/helm/values.yaml).

The file is open when step 8 returns the file bytes, or a presigned URL whose download returns them. To check this flow from a terminal without an application, follow [Test with curl on a Full Deployment](../getting_started/full/test-with-curl.md).

After the file is open, the application can also use these optional services:

- The **Metadata API** to check the scene's review status. See [Metadata API](../getting_started/metadata.md).
- The **Thumbnail Service** to request a preview. See [Thumbnail Service](../getting_started/full/thumbnails.md).

| If this step fails | Typical response | Where to look |
| --- | --- | --- |
| Sign-in settings (step 1) | `401` from `/api/v1/auth-config`, or a DNS or TLS failure such as `curl: (6) Could not resolve host` | Route and hostname in [Ingress Access recovery](../getting_started/full/ingress.md#recover-from-a-failure). |
| Sign-in (step 2) | The identity provider returns no access token. | Client ID and scope that Discovery publishes, in [Check Sign-In Bootstrap and Enforcement](../getting_started/full/ingress.md#check-sign-in-bootstrap-and-enforcement). |
| Catalog request (steps 3 and 5) | The catalog lacks the expected service, or gRPC fails while REST works | Internal and external catalogs in [Check both catalogs](../getting_started/full/discovery.md#check-both-catalogs), then [Ingress Access recovery](../getting_started/full/ingress.md#recover-from-a-failure). |
| Token validation (step 4) | `401 Unauthorized` | Issuer, audience, expiration and client scope in [Check a request](../getting_started/full/troubleshooting.md#check-a-request). |
| File request (step 6) | `404 Not Found` | URL prefix, catalog version and encoded address in [Check a request](../getting_started/full/troubleshooting.md#check-a-request). |
| Permission check (step 7) | `403 Forbidden` or `PERMISSION_DENIED` | Principal ID, exact path and action in [Check a request](../getting_started/full/troubleshooting.md#check-a-request). |
| File download (step 8) | Downloaded bytes differ from the original, or a presigned URL no longer works | File version and backend in [Test with curl on a Full Deployment](../getting_started/full/test-with-curl.md#verify-discovery-and-read-the-file). Request a new presigned URL after `presignedExpiration`. |
| Metadata API (optional) | `CODE_NOT_FOUND` or `CODE_PERMISSION_DENIED` | Resource address, key and test identity in [Recover and Integrate](../getting_started/metadata.md#recover-and-integrate). |
| Thumbnail Service (optional) | An empty `thumbnails` list | Source event, worker queue and destination in [Enable automatic previews](../getting_started/full/thumbnails.md#enable-automatic-previews). |

With **Notifications**, an application can subscribe to changes to a file or directory. For example, a simulation tool can alert an engineer when a new scene version becomes available.

## How the repositories fit together

```{raw} html
:file: ../images/omniverse-content-services.svg
```

**Figure: Omniverse Content Services component map.** The diagram stacks five layers; the usd-content-workspace layer has two rows, Enrich and Adapt. Two-headed arrows connect each layer to the next: each compute environment to usd-caches, usd-caches to the Application layer, the Application layer to usd-content-workspace, and usd-content-workspace to each of your three system types. Text equivalent, top to bottom:

| Layer | Boxes, with the diagram's label for each |
| --- | --- |
| Your Compute | Workstation; Cloud; On-prem |
| usd-caches | Caching: "Reuse files and derived data near compute" |
| Application | Omniverse ecosystem: "Applications, tools, content agents and simulation workflows". Inside it, ovstorage, the client and USD resolver: "Connect once to access content across systems" |
| usd-content-workspace, Enrich row | usd-search: "Search by text or image"; Thumbnails: "Preview before use"; ovlive: "Live USD edits"; ovpackage: "Reuse exact scene inputs" |
| usd-content-workspace, Adapt row | Storage: "Read, save and version your content"; Permissions: "Control access to your content"; User identity: "Use existing user information"; Metadata: "Keep context with your content"; Notifications: "React when content changes"; Discovery: "Find services and API versions" |
| Your Systems | Local & network storage; Cloud storage; PLM (product lifecycle management) & content systems |

usd-search, ovlive and ovpackage are separate repositories drawn inside the usd-content-workspace frame. Thumbnails and the six Adapt boxes are folders of the usd-content-workspace repository.

For help choosing components across repositories, open the [Omniverse Content Services skill](https://github.com/NVIDIA/skills/blob/main/skills/omniverse-content-services/SKILL.md). Select a component to open its source. When [handing off a deployment](../getting_started/full/wrapping-up.md#hand-off-the-installation), include the Discovery URL or Storage endpoint, service and API versions and the sign-in method. Keep credentials private. See [Repo layout](components.md) for the API specifications and tests in the usd-content-workspace repository.

| Repository | Capabilities | How it fits in |
| --- | --- | --- |
| [<strong style="white-space: nowrap">usd-content-workspace</strong>](https://github.com/NVIDIA-Omniverse/usd-content-workspace)<br><small>(this repository)</small> | Defines APIs for content access and management and provides services that implement them. | Connects applications to your storage, identity and access policies. |
| [**ovstorage**](https://github.com/NVIDIA-Omniverse/ovstorage) | Gives clients one interface for local files, HTTP, cloud storage and usd-content-workspace. | Use the standalone CLI or embed the library in an application to connect to your deployment. |
| [**ovpackage**](https://github.com/NVIDIA-Omniverse/ovpackage) | Tracks dependencies, catalogs content by hash and supports publishing, installing, validating and patching packages. | Publish and retrieve packages through a usd-content-workspace deployment, a local filesystem or supported cloud storage to reproduce specific content versions. |
| [**ovlive**](https://github.com/NVIDIA-Omniverse/ovlive) | Lets multiple users edit USD layers together in real time. | Add the [Live Edit Service](../getting_started/full/live-edit.md) to your deployment so applications can share edits. |
| [**usd-caches**](https://github.com/NVIDIA-Omniverse/usd-caches) | Caches files and derived data near applications and compute jobs. | Reuse downloaded content and generated data across repeated runs. |
| [**usd-search**](https://github.com/NVIDIA-Omniverse/usd-search) | Finds assets by text, image, metadata or scene structure. | Index content through the Storage API so users can find assets before opening a scene. |

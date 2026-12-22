<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Capabilities

Follow a client connection from ingress through authentication and service discovery to content access. Applications use the remaining capabilities as needed. For installation steps, see [Full Deployment](deploy.md).

| Name | Capability |
| --- | --- |
| [**Contour ingress**](full/ingress.md) | Routes HTTPS and gRPC requests from outside the cluster to the right services. |
| [**Envoy authentication extension**](full/authentication.md) | Validates access tokens issued by your identity provider before requests reach protected services. |
| [**Discovery Service**](full/discovery.md) | Gives clients one URL for finding service endpoints and supported API versions. |
| [**User Info Service**](full/userinfo.md) | Looks up users, groups and memberships in Microsoft Entra ID through Microsoft Graph. |
| [**Storage Service**](full/storage.md) | Reads and writes files and folders in S3 or Azure Blob Storage. Returns file contents or a temporary download URL and exposes available versions. With a metadata database, it also serves the [Metadata API](metadata.md). |
| [**Permission Service**](full/permissions.md) | Evaluates whether a user or service can perform an action on a resource. Administrators manage policies through the Permission UI. |
| [**Notifications**](full/notifications.md) | The **Event Aggregation Service** sends changes to **RabbitMQ**, which queues them for delivery. The **Event Consumer Service** delivers matching events to subscribers watching a file or directory. |
| [**Thumbnail Service**](full/thumbnails.md) | Generates previews with a conversion worker and associates each preview with its source asset. |
| [**Storage Navigator**](full/navigator.md) | Gives users a browser interface for finding, uploading and downloading content and inspecting metadata. |
| [**Live Edit Service**](full/live-edit.md) | Lets multiple users edit USD layers together. This optional service comes from the companion ovlive project. |
| [**USD Search (experimental)**](full/usd-search.md) | Finds assets by text or image. All search users share the indexer’s view of Storage. |

## Discovery is always required

Every supported deployment includes the Discovery Service, even a minimal one with only Storage. Clients such as Kit, the Client Library and Storage Navigator start from a Discovery URL. From it they get each service's endpoint, the API versions it supports and the sign-in settings for your identity provider. Add other capabilities only when a workflow needs them.

Some clients can also connect to a Storage endpoint directly, for example with the Client Library's `OMNI_STORAGE_HOST` and `OMNI_STORAGE_PORT` settings or a `grpc://` address in ovstorage. Use a direct connection only for development and testing. It skips the API versions and sign-in settings that Discovery provides, so it isn't a supported way to deploy.

Choose a [Quickstart](quickstart.rst) or [customize an API implementation](customize.rst). If an operator gave you a Discovery URL, [test with curl](full/test-with-curl.md). For search, packaging and caching, see [how the repositories fit together](../overview/content_services.md#how-the-repositories-fit-together).

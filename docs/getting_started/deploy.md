<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Full Deployment

Deploy the reference services to a private Kubernetes cluster. Start with **Storage**, add **Notifications** if you need events, then register services with **Discovery**. Prepare ingress before configuring identity and policies. Activate the routes only after you verify those controls. Use one checkout for the images, Helm charts and tests. [Live Edit](full/live-edit.md) uses a separate pinned revision of the public ovlive repository.

For EKS or AKS, start with [managed Kubernetes](full/requirements.md#managed-kubernetes). For workflows that also need clients, packages, caches, search or live editing, see the [Omniverse Content Services skill](https://github.com/NVIDIA/skills/blob/main/skills/omniverse-content-services/SKILL.md) and [companion repositories](../overview/content_services.md#how-the-repositories-fit-together).

## Before you begin

1. Review [Requirements](full/requirements.md). Confirm your target cluster, registry, storage backend and identity provider. Select the test context and prepare the private values directory. Keep credentials and site configuration outside the checkout.
2. [Build the service images](full/build.md) on a Linux AMD64 host. Record the source revision and image IDs. From a Mac, you can direct your coding agent to the Linux host.
3. [Publish the selected images](full/build.md#move-images-to-a-shared-cluster) to a registry your cluster can access. Verify the image tags in the Helm overrides.

## How the components connect

![Clients reach the cluster through authenticated ingress. Discovery lists endpoints. Storage connects to S3 or Azure. Optional services provide policies, directory lookups, previews, notifications and live editing.](../images/full-deployment.svg)

**Ingress** sends client requests through the **Envoy auth extension**. **Discovery** directs clients to service endpoints. **User Info** resolves directory identities. **Storage** checks **Permissions** before accessing files and metadata. **Notifications** deliver change events to subscribers, including **Thumbnails**. **Storage Navigator** browses the result. The optional **USD Search** experiment indexes shared content through the Storage API. **Live Edit** checks access to a base layer and coordinates edits through Valkey.

## Deploy to a private test environment

Use the [test kubeconfig and private values directory](full/requirements.md#select-a-test-cluster) throughout. Keep the services private until the authentication and permission checks pass. If a step fails, [troubleshoot it](full/troubleshooting.md) before installing services that depend on it.

**Prompt**

```text
Read AGENTS.md and docs/getting_started/deploy.md. Verify the approved
Kubernetes context, namespace, registry, image tags and private values
directory. Stop if the target differs or a required setting is missing.
Follow the installation sequence for the services I selected. Show each
command and its expected result, keeping secrets out of the output.
Check each rollout and run the documented integration tests against this
cluster. Report the revision, endpoints, results and skipped checks.
```

1. [Install Storage](full/storage.md) and check the test backend.
2. [Install Notification Services](full/notifications.md) if you need events or automatic thumbnails. Keep the consumer internal and wait to connect the change feed.
3. [Install Discovery](full/discovery.md) and find Storage in the internal catalog.
4. [Prepare ingress](full/ingress.md). Check Contour, DNS and TLS. Leave the routes disabled.
5. [Configure authentication](full/authentication.md) and install the Envoy extension.
6. [Connect User Info](full/userinfo.md) and check directory synchronization.
7. [Install Permissions](full/permissions.md), then [apply the protected routes](full/ingress.md#apply-protected-routes). Verify sign-in, allowed access and denied requests. If you installed Notifications, [activate the consumer and test delivery](full/notifications.md#activate-the-consumer).
8. [Deploy Storage Navigator](full/navigator.md) for browser access.
9. Optionally, [deploy USD Search (experimental)](full/usd-search.md) and find a known indexed asset through its private gateway.
10. [Enable Thumbnails](full/thumbnails.md) for automatic previews.
11. [Connect Live Edit](full/live-edit.md) for collaborative editing.

## Verify before sharing

[Test with curl](full/test-with-curl.md) to verify Discovery and read a known file. Run the [access check](full/integration-tests.md#compare-two-identities) before [Testing in Kit](full/kit-testing.md). Complete the [integration tests](full/integration-tests.md) for each enabled workflow. Check [observability](full/observability.md) and [scalability](full/scalability.md) before the [handoff](full/wrapping-up.md). On failure, use [Troubleshooting](full/troubleshooting.md) and repeat the failed check before proceeding.

```{toctree}
:hidden:
:titlesonly:
:maxdepth: 1

full/requirements
full/build
full/storage
full/notifications
full/discovery
full/ingress
full/authentication
full/userinfo
full/permissions
full/navigator
full/usd-search
full/thumbnails
full/live-edit
full/test-with-curl
full/kit-testing
full/integration-tests
full/observability
full/scalability
full/troubleshooting
full/wrapping-up
```

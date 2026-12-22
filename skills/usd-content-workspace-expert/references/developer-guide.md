# Developer guide by task

Use the guide from the same checkout as the code. The [documentation home](../../../docs/index.rst), [documentation index](../../../docs/README.md) and [coding agent examples](../../../docs/agents.md) introduce the workflows. For the underlying contracts and configuration details, return to the [expert references](index.md).

## Choose a path

- Read the [overview](../../../docs/overview/content_services.md), [choose capabilities](../../../docs/getting_started/choosing_components.md) and locate the code in the [repository layout](../../../docs/overview/components.md).
- Check [service versions](../../../docs/overview/service_versions.md), [source and releases](../../../docs/overview/source_and_releases.md) and [dependency licenses](../../../docs/licenses/third-party-dependencies.md).
- Use [Quickstart](../../../docs/getting_started/quickstart.rst) to select a path. For a workstation without Kubernetes, [build one executable](../../../docs/getting_started/local.md) and verify that data survives a restart. For separate processes, see the [local deployment reference](deploy-local-process.md).

## Test a Python adapter on MicroK8s

Follow [Local Developer Deployment](../../../docs/getting_started/dev-cluster.md) in order. Keep the development endpoints on loopback.

1. Check [workstation requirements](../../../docs/getting_started/developer/requirements.md), [package the adapter](../../../docs/getting_started/developer/get-started.md) and [build and import the image](../../../docs/getting_started/developer/containerize.md).
2. [Deploy Storage](../../../docs/getting_started/developer/deploy-storage.md), [configure static Discovery](../../../docs/getting_started/developer/configure-discovery.md) and [connect the services](../../../docs/getting_started/developer/deploy-the-stack.md).
3. [Compare file bytes with curl](../../../docs/getting_started/connect.md) and optionally [open the scene in Kit](../../../docs/getting_started/developer/kit-testing.md).
4. [Pause the adapter and retain the volume](../../../docs/getting_started/developer/wrapping-up.md). The optional [kind lab](../../../docs/getting_started/full/lab.md) exercises the reference services on an isolated cluster.

## Deploy a private stack

For EKS and AKS, start with the [deployment references](index.md) and check cluster access before applying charts.

Use [Full Deployment](../../../docs/getting_started/deploy.md) for the installation order. On failure, follow [Troubleshooting](../../../docs/getting_started/full/troubleshooting.md) and repeat the failed check before dependent steps.

1. Confirm [cluster and registry requirements](../../../docs/getting_started/full/requirements.md), then [build and publish the selected images](../../../docs/getting_started/full/build.md).
2. Install [Storage](../../../docs/getting_started/full/storage.md), optional [Notifications](../../../docs/getting_started/full/notifications.md) and [Discovery](../../../docs/getting_started/full/discovery.md). Keep the consumer internal.
3. Prepare [ingress](../../../docs/getting_started/full/ingress.md) with routes disabled. Configure [authentication](../../../docs/getting_started/full/authentication.md), [User Info](../../../docs/getting_started/full/userinfo.md) and [Permissions](../../../docs/getting_started/full/permissions.md). Then [enable protected routes](../../../docs/getting_started/full/ingress.md#apply-protected-routes) and verify access before [activating the consumer](../../../docs/getting_started/full/notifications.md#activate-the-consumer).
4. Add [Storage Navigator](../../../docs/getting_started/full/navigator.md), experimental [USD Search](../../../docs/getting_started/full/usd-search.md), [Thumbnails](../../../docs/getting_started/full/thumbnails.md) or [Live Edit](../../../docs/getting_started/full/live-edit.md) as needed.
5. [Check a known file with curl](../../../docs/getting_started/full/test-with-curl.md), [compare two identities](../../../docs/getting_started/full/integration-tests.md#compare-two-identities), [test in Kit](../../../docs/getting_started/full/kit-testing.md) and complete the [integration checks](../../../docs/getting_started/full/integration-tests.md).
6. Verify [observability](../../../docs/getting_started/full/observability.md) and [scalability](../../../docs/getting_started/full/scalability.md) before [handoff](../../../docs/getting_started/full/wrapping-up.md).

## Connect an application or upgrade

- [Connect your application](../../../docs/getting_started/integrate.md) takes a client from sign-in through the Discovery catalog to a REST and gRPC round trip and a change event.
- Before moving a deployment from 0.x, follow [Upgrade from 0.x to 1.0](../../../docs/overview/migration-1.0.md) and check the [known issues](../../../docs/overview/known-issues.md) of the target release.

## Implement a compatible service

Start with [Customize](../../../docs/getting_started/customize.rst) and choose the contract and checks for your implementation.

| Goal | Guide |
| --- | --- |
| Connect a storage backend | [Storage](../../../docs/getting_started/implement.md) |
| Advertise services and capabilities | [Discovery](../../../docs/getting_started/discovery.md) |
| Make access decisions | [Permissions](../../../docs/getting_started/permissions.md) |
| Resolve users and groups | [User Info](../../../docs/getting_started/user-identity.md) |
| Store key/value pairs | [Metadata](../../../docs/getting_started/metadata.md) |
| Publish or consume events | [Notifications](../../../docs/getting_started/notifications.md) |
| Associate and retrieve previews | [Thumbnails](../../../docs/getting_started/thumbnails.md) |

# Production stack (S3 / Azure Blob Storage)

> **Applies to:** NVIDIA Storage Service (S3/Azure production adapter), Auto Discovery, Contour ingress, Storage Navigator, plus how notifications, auth, permissions, user info, thumbnails, and Live Edit plug in · **Released:** Developer Guide 1.3.0 inventory — `storage-service` 1.2.3, `auto-discovery-service` 1.1.1, `storage-navigator` 1.0.4 (others in [released-inventory.md](versions-released-inventory.md)) · **This repo's snapshot:** Storage Service source ([`CHANGELOG.md`](../../../storage/reference/storage-service/CHANGELOG.md)); operator source ([`Cargo.toml`](../../../discovery/reference/discovery-service/operator/Cargo.toml)); Navigator 1.0.6 ([`package.json`](../../../examples/navigator-ui/package.json)) · **Sources:** the [source skill package](../NOTICE.md); [`storage/reference/storage-service/docs/`](../../../storage/reference/storage-service/docs/deployment.rst); chart `values.yaml` and templates linked below

The production stack uses the NVIDIA Storage Service in front of S3, S3-compatible stores, or Azure Blob Storage, and composes other services around it. For [EKS or AKS](deploy-managed-kubernetes.md), check the cluster, registry, identity and ingress prerequisites before choosing values. Start with Storage and Discovery; add the rest as the workflow needs them, and replace any reference service with your own implementation of its contract ([stack-replaceable-and-modular.md](stack-replaceable-and-modular.md)). For a single workstation, a local cluster ([deploy-local-development.md](deploy-local-development.md)) or plain local processes ([deploy-local-process.md](deploy-local-process.md)) are lighter options.

Before you configure anything, establish which versions you are deploying ([versions-capture-a-deployment.md](versions-capture-a-deployment.md) for an existing deployment, [released-inventory.md](versions-released-inventory.md) for a new one), then read that chart's `helm show values` output and the component `CHANGELOG.md`/migration guide. Keys in this repository's snapshot charts can differ from the released charts.

Install production from the prebuilt containers and Helm charts in the [usd-content-workspace NGC collection](https://catalog.ngc.nvidia.com/orgs/nvidia/teams/omniverse/collections/storage_apis) unless you own builds of your own ([deploy-artifact-access.md](deploy-artifact-access.md) for access and pull secrets, [deploy-building-from-source.md](deploy-building-from-source.md) otherwise).

| Read | For |
| --- | --- |
| [deploy-production-stack-storage-service.md](deploy-production-stack-storage-service.md) | Backend choice, IAM/RBAC, S3 / S3-compatible / Azure values, workload identity, install, Discovery registration, validation |
| [deploy-production-stack-ingress-and-tls.md](deploy-production-stack-ingress-and-tls.md) | Contour, DNS, certificates, per-chart `httpProxy` values, the shared ingress overlay, enabling the auth extension |
| [deploy-production-stack-validation.md](deploy-production-stack-validation.md) | End-to-end checks from inside the cluster, through ingress, with authentication, and from Kit |
| [deploy-discovery.md](deploy-discovery.md) | Auto Discovery operator (and the legacy static chart) |
| [deploy-navigator.md](deploy-navigator.md) | Storage Navigator |
| [deploy-script-templates.md](deploy-script-templates.md) | Repeatable per-service scripts and values layout |

## Layers

| Layer | Services | Required | Reference |
| --- | --- | --- | --- |
| Core | Storage Service, Discovery | Yes | [deploy-production-stack-storage-service.md](deploy-production-stack-storage-service.md), [deploy-discovery.md](deploy-discovery.md) |
| Ingress | Contour (HTTPProxy) | For clients outside the cluster | [deploy-production-stack-ingress-and-tls.md](deploy-production-stack-ingress-and-tls.md) |
| Authentication | Envoy auth extension (OIDC) | For any exposed deployment | [deploy-permissions-and-auth.md](deploy-permissions-and-auth.md) |
| Authorization | Permission Service, Permission UI | When access policy is enforced | [deploy-permissions-and-auth.md](deploy-permissions-and-auth.md) |
| Identity lookup | Microsoft Graph User Info Service | For user/group display and lookup | [deploy-userinfo.md](deploy-userinfo.md) |
| Notifications | RabbitMQ, Event Aggregation, Event Consumer | For event-driven clients | [deploy-notifications.md](deploy-notifications.md), [operate-notifications.md](operate-notifications.md) |
| Thumbnails | Thumbnail Service and task worker | For previews | [deploy-thumbnails.md](deploy-thumbnails.md) |
| Live collaboration | Live Edit service (released chart 0.1.1; source not in this repository) | For live sessions | [deploy-live-edit.md](deploy-live-edit.md) |
| Search | [USD Search](../../../docs/getting_started/full/usd-search.md) | Optional external index, separate GPU requirements | [Access limits](../../../docs/getting_started/full/usd-search.md#before-you-begin) |
| UI | Storage Navigator | Optional | [deploy-navigator.md](deploy-navigator.md) |
| Tests | Storage API integration tests (released chart) | Recommended after changes | [test-integration-tests.md](test-integration-tests.md) |

## Order of installation

Use [Full Deployment](../../../docs/getting_started/deploy.md#deploy-to-a-private-test-environment) for the source charts. Start with [requirements](../../../docs/getting_started/full/requirements.md) and [build and registry checks](deploy-building-from-source.md). Validate each selected step before proceeding.

1. Install [Storage](../../../docs/getting_started/full/storage.md) privately. Check the backend and metadata binding.
2. For events, install [RabbitMQ, Aggregation and Consumer](../../../docs/getting_started/full/notifications.md) with the consumer route off. Defer the feed.
3. Install [Discovery](../../../docs/getting_started/full/discovery.md) and find Storage internally.
4. [Prepare ingress](../../../docs/getting_started/full/ingress.md) with DNS, TLS and Contour. Leave routes disabled.
5. Install [Envoy authentication](../../../docs/getting_started/full/authentication.md), connect [User Info](../../../docs/getting_started/full/userinfo.md), then seed [Permissions](../../../docs/getting_started/full/permissions.md) and enable enforcement.
6. [Apply protected routes](../../../docs/getting_started/full/ingress.md#apply-protected-routes). Verify anonymous rejection, sign-in bootstrap and separate allowed and denied users. Then [activate the consumer](../../../docs/getting_started/full/notifications.md#activate-the-consumer), attach the change feed and test delivery.
7. Add [Navigator](../../../docs/getting_started/full/navigator.md), [experimental USD Search](../../../docs/getting_started/full/usd-search.md), [Thumbnails](../../../docs/getting_started/full/thumbnails.md) and [Live Edit](../../../docs/getting_started/full/live-edit.md) as needed. Search results are visible to everyone who can reach the API. Limit the indexer to content shared by the entire audience.
8. Check [curl](../../../docs/getting_started/full/test-with-curl.md), [two identities](../../../docs/getting_started/full/integration-tests.md#compare-two-identities), [Kit](../../../docs/getting_started/full/kit-testing.md) and [workflow integration](../../../docs/getting_started/full/integration-tests.md). Record failures and skips. [Troubleshoot](../../../docs/getting_started/full/troubleshooting.md) before continuing to [handoff](../../../docs/getting_started/full/wrapping-up.md).

## Prerequisites

From the released guide, as recorded by the source skill package: Kubernetes 1.31+, kubectl 1.32+, Helm 3. The Storage Service PostgreSQL metadata backend independently needs Kubernetes 1.29+ (native sidecar for the token provisioner; [`storage-metadata.rst`](../../../storage/reference/storage-service/docs/helm/storage-metadata.rst)). Compute nodes suffice; no GPUs are needed for this layer. The guide's example sizing is 32 vCPU / 128 GiB nodes (AWS m5.8xlarge, Azure Standard_D32as_v4); size from measured load ([operate-scalability.md](operate-scalability.md)).

## Layered values

For the source guide, use its [private overrides](../../../docs/getting_started/full/values/) and [per-release arguments](../../../docs/getting_started/full/check-charts.sh). The layout below describes the separate released examples.

Each Helm install takes several `-f` files; later files override earlier ones:

1. Per-service base values (`storage-values.yaml`, `discovery-values.yaml`, `navigator-values.yaml`, ...).
2. A shared `ingress-values.yaml` with `httpProxy.enabled`, `httpProxy.fqdn.domain`, `httpProxy.tls.*`, and `httpProxy.authExtension.enabled`. These keys exist with the same meaning in the Storage, Auto Discovery, and Navigator snapshot charts (Navigator has no `authExtension`; extra keys are ignored). Check every other chart's schema before applying the shared overlay to it.
3. `oidc-config.yaml` with `openId.*`, applied to Discovery (and to the charts in [deploy-permissions-and-auth.md](deploy-permissions-and-auth.md) that use the same keys).

Keep every values file in version control without secrets; secrets come from Kubernetes Secrets referenced by the values. See [deploy-script-templates.md](deploy-script-templates.md).

## Ports

Snapshot chart defaults; confirm against the chart you install.

| Service | gRPC | REST / HTTP | Other | Source |
| --- | --- | --- | --- | --- |
| Storage Service | 8011 (`service.grpc.port`) | 8012 (`service.rest.port`) | metrics 8013 when `service.metrics.enabled`; gRPC probe 8100 | [`values.yaml`](../../../storage/reference/storage-service/helm/values.yaml), [`deployment.yaml`](../../../storage/reference/storage-service/helm/templates/storage-service/deployment.yaml) |
| Auto Discovery | — | internal 8080, external 8081 | probes `GET /api/v2beta/services` on internal | [`values.yaml`](../../../discovery/reference/discovery-service/operator/helm/auto-discovery-service/values.yaml) |
| Legacy Discovery | — | 8080 | `/health` | [`configmap.yaml`](../../../discovery/reference/discovery-service/chart/helm/templates/configmap.yaml) |
| Storage Navigator | — | 8080 (`service.port`) | — | [`values.yaml`](../../../examples/navigator-ui/helm/storage-navigator/values.yaml) |
| Notifications, Permission Service, Permission UI, User Info, Thumbnails, Live Edit | see their deploy references | | | [deploy-notifications.md](deploy-notifications.md), [deploy-permissions-and-auth.md](deploy-permissions-and-auth.md), [deploy-userinfo.md](deploy-userinfo.md), [deploy-thumbnails.md](deploy-thumbnails.md), [deploy-live-edit.md](deploy-live-edit.md) |

The source skill package lists Navigator on port 80 and Discovery on 8080 only; the snapshot charts use 8080 for Navigator and 8080/8081 (internal/external) for Auto Discovery.

## Secrets this layer uses

| Secret | Keys | Used by |
| --- | --- | --- |
| `ngcpull-secret` (any name) | registry credentials | every chart's pull-secret value |
| Backend credentials, only when static keys are chosen | e.g. `STORAGE_SERVICE_AWS_ACCESS_KEY_ID_1`, `STORAGE_SERVICE_AWS_SECRET_ACCESS_KEY_1`, or `STORAGE_SERVICE_AZURE_STORAGE_KEY_1` | Storage Service via `extraEnvFrom`/`extraEnvs` |
| TLS certificate | `tls.crt`, `tls.key` | Contour HTTPProxy `httpProxy.tls.secretName` |

Prefer workload identity (EKS IRSA, AKS Workload Identity) over static backend keys. Notification, OIDC, Permission Service, and Live Edit secrets are described by their owners' references. Keep NGC, backend, service-identity, and caller credentials separate; none substitutes for another.

## Security baseline

- Do not expose any Storage, Discovery, or Navigator route outside the cluster without TLS and the auth extension; the Storage Service trusts what reaches it.
- Discovery visibility (`internal`/`external`/`both`) controls catalog output only. It is not access control.
- The source operator uses namespace Roles by default. Review [watch scope and RBAC](deploy-discovery.md#rbac-and-least-privilege) before adding namespaces.
- Default CORS: Storage renders `allowOrigin: []` as a regex allowing any subdomain of `httpProxy.fqdn.domain`; Auto Discovery allows `*` for `GET`. Set explicit origins when other subdomains or origins are not trusted ([deploy-production-stack-ingress-and-tls.md](deploy-production-stack-ingress-and-tls.md#cors-defaults)).
- See [stack-security.md](stack-security.md) for the stack-wide review.

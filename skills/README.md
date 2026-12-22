# Workspace skills for v0.2

Open the [workspace expert](usd-content-workspace-expert/SKILL.md) from the same checkout as the [developer guides](../docs/getting_started/quickstart.rst). **This checkout is the v0.2.0 release.** Use the [component versions](usd-content-workspace-expert/references/versions-source-snapshot.md) for source work and the [published inventory](usd-content-workspace-expert/references/versions-released-inventory.md) for NGC artifacts. Check [running versions](usd-content-workspace-expert/references/versions-capture-a-deployment.md) before changing an existing installation.

Planning a workflow across products? Start with the [Omniverse Content Services skill](https://github.com/NVIDIA/skills/blob/main/skills/omniverse-content-services/SKILL.md) or [find a companion repository](usd-content-workspace-expert/SKILL.md#related-experts).

| Build and deployment path | Configuration and checks |
| --- | --- |
| [Local processes without Kubernetes](usd-content-workspace-expert/references/deploy-local-process.md) | [Build one executable](../docs/getting_started/local.md) or [run separate processes](usd-content-workspace-expert/references/deploy-local-process-reference-services.md). Verify persistence after restart. |
| [Local developer deployment](../docs/getting_started/dev-cluster.md) | Package the Python adapter, deploy to MicroK8s with static Discovery and compare file bytes. The [kind lab](../docs/getting_started/full/lab.md) tests the reference services separately. |
| [Amazon EKS or Azure AKS](usd-content-workspace-expert/references/deploy-managed-kubernetes.md) | [Provider links](../docs/getting_started/full/requirements.md#managed-kubernetes), cluster checks, registry access and workload identity for S3 or Azure Blob. |
| [Full Deployment](../docs/getting_started/deploy.md) | [Build images](../docs/getting_started/full/build.md), [render charts](../docs/getting_started/full/build.md#check-all-charts-without-deploying) and [test the selected workflows](../docs/getting_started/full/integration-tests.md). |

## Service builds, configuration and APIs

Look up the [version declared by each service](usd-content-workspace-expert/references/versions-source-snapshot.md#where-each-version-lives). Use the names below with the [image helper](../docs/getting_started/full/images.sh) from the repository root. The [build reference](usd-content-workspace-expert/references/deploy-building-from-source.md) covers contexts and prerequisites. Apply [site values](../docs/getting_started/full/values/) before generated image overrides. Follow the [installation sequence](../docs/getting_started/deploy.md#deploy-to-a-private-test-environment) for dependencies and route activation.

| Service or image target | Configure and verify | Contract and implementation tests |
| --- | --- | --- |
| `storage-service` | [Object storage](../docs/getting_started/full/storage.md) | [Storage API](usd-content-workspace-expert/references/apis-storage.md) · [Adapter tests](../docs/getting_started/implement.md) |
| Metadata runs in Storage | [Bind a metadata backend](../storage/reference/storage-service/docs/helm/storage-metadata.rst) | [Metadata API](usd-content-workspace-expert/references/apis-metadata.md) · [Round trip](../docs/getting_started/metadata.md) |
| `event-aggregation-service`, `event-consumer-service` | [Broker, publisher and consumer](../docs/getting_started/full/notifications.md) | [Notification APIs](usd-content-workspace-expert/references/apis-notifications.md) · [Both suites](../docs/getting_started/notifications.md) |
| `auto-discovery-service` or [static nginx chart](../docs/getting_started/developer/configure-discovery.md) | [Watch services](../docs/getting_started/full/discovery.md) | [Discovery API](usd-content-workspace-expert/references/apis-discovery.md) · [Catalog and capabilities checks](../docs/getting_started/discovery.md) |
| `envoy-auth-extension` | [Prepare ingress](../docs/getting_started/full/ingress.md) · [Configure the validator](../docs/getting_started/full/authentication.md) | [Envoy authorization checks](usd-content-workspace-expert/references/deploy-permissions-and-auth-envoy-auth-extension.md) |
| `microsoft-graph-userinfo-service` | [Directory and cache](../docs/getting_started/full/userinfo.md) | [User Info API](usd-content-workspace-expert/references/apis-userinfo.md) · [Directory fixtures](../docs/getting_started/user-identity.md) |
| `permission-service`, `permission-ui` | [Policies and enforcement](../docs/getting_started/full/permissions.md) · [Admin UI](../docs/getting_started/full/navigator.md) | [Permission API](usd-content-workspace-expert/references/apis-permissions.md) · [Decision tests](../docs/getting_started/permissions.md) |
| `storage-navigator` | [Discovery and browser configuration](../docs/getting_started/full/navigator.md) | [Read-only lab](../docs/getting_started/full/lab.md#test-storage-navigator-on-kind) |
| USD Search, external experiment | [Configure a private index](../docs/getting_started/full/usd-search.md) | [Find a known asset](../docs/getting_started/full/usd-search.md#verify-a-known-asset) |
| `thumbnail-service`, `thumbnail-task-worker` | [Preview generation](../docs/getting_started/full/thumbnails.md) | [Thumbnail API](usd-content-workspace-expert/references/apis-thumbnails.md) · [Conformance](../docs/getting_started/thumbnails.md) |
| `live-edit-service`, separate [ovlive build](../docs/getting_started/full/live-edit.md#build-the-companion) | [Protected access and Valkey](../docs/getting_started/full/live-edit.md) | [Live API](usd-content-workspace-expert/references/apis-live-edit.md) · [Two-client test](../docs/getting_started/full/live-edit.md#verify-a-real-session) |

## Component skills

The [reference index](usd-content-workspace-expert/references/index.md) covers all services. These specialized skills ship with their components.

- [Storage Navigator CLI](../examples/navigator-cli/.agents/skills/storage-navigator-cli/SKILL.md)
- [Storage API contract map](../storage/api/skills/storage-api-contract-map/SKILL.md)
- [Storage Service configuration](../storage/reference/storage-service/skills/storage-service/SKILL.md) and [build pointers](../storage/skills/README.md)
- [Permission Service](../permissions/reference/permission-service/skills/permission-service-docs/SKILL.md)
- [User Info Service](../user-identity/reference/microsoft-graph-userinfo-service/skills/userinfo-service-docs-map/SKILL.md)

[AGENTS.md](../AGENTS.md) routes repository work to the expert. Both `.agents/skills` and `.claude/skills` link here. They are aliases of this folder, not separate copies, so `usd-content-workspace-expert` is the only root skill. The component skills above stay in their snapshot directories and are maintained by their source projects.

## Skill layout

The workspace expert follows the agent skill catalog layout:

- `SKILL.md` holds the frontmatter, when to use the skill, the workflow and troubleshooting routes.
- `references/` is one flat folder of agent-facing pages. Page names keep their topic as a prefix, such as `deploy-local-process-single-host.md`. Pages that indexed a topic end in `-index.md`, and the reference index is [`references/index.md`](usd-content-workspace-expert/references/index.md).
- [`NOTICE.md`](usd-content-workspace-expert/NOTICE.md) carries the license statement and the attribution for adapted material. Keep it with the skill when it is copied or installed.

Human-facing material such as this page stays outside the skill folder. Add new reference pages to `references/` without subfolders or `README.md` files, link them from `references/index.md`, and keep their links relative.

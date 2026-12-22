<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Discovery Service

The **Auto Discovery operator** (Helm release `auto-discovery-service`, called *the operator* on this page) queries annotated Kubernetes Services and publishes a catalog of their API versions and endpoints. Clients can use one URL even as services change. Use the [static chart](../developer/configure-discovery.md) for adapters without a Discovery capabilities implementation.

| Term | Meaning on this page |
| --- | --- |
| Catalog | JSON document returned by `GET /api/v2beta/services`. The internal catalog (port 8080) lists cluster DNS URLs. The external catalog (port 8081) lists URLs taken from HTTPProxy routes or external-endpoint annotations. |
| `/api/v2/services` | Compatibility alias of `/api/v2beta/services` with the identical response, kept for clients written before the v2beta path. This page checks the canonical v2beta path. |
| Capabilities API | The API each target service implements to list its own APIs: gRPC `CapabilitiesService.ListServices`, or REST `GET /v1beta/services` for services without a gRPC port. |
| gRPC | The remote procedure call protocol that Storage and Live Edit serve on their gRPC ports. |
| RBAC | Kubernetes role-based access control. The chart grants the operator read access to Services and HTTPProxies through a Role and RoleBinding named `auto-discovery-service.storage-apis`. |
| uv | The Python project runner used to start the [catalog conformance runner](../../../discovery/reference/discovery-service/operator/conformance/README.md). |
| `schema-version` | Integer field at the top of the catalog. It is always `2` for this representation. |

## Before you begin

Complete [Storage](storage.md). Use the same private kubeconfig, `storage-apis` namespace and `VALUES` directory. The [operator image](build.md#build-the-first-pair) must be available to the cluster. You need namespaced RBAC access and a client with curl, jq and uv.

- The `/api/v2beta/services` path requires operator 1.2.0 or later ([operator changelog](../../../discovery/reference/discovery-service/operator/CHANGELOG.md)). The source in this repository qualifies.
- Every namespace listed in `config.kubeNamespace` must exist before you install, because the chart creates a Role in each one.
- The conformance runner needs Python 3.11 or later. uv can provision it.

## Register services

Check `$VALUES/discovery.yaml` against the [operator values](../../../discovery/reference/discovery-service/operator/helm/auto-discovery-service/values.yaml). Annotate the Kubernetes **Service** in its owning chart. The operator prefers a named `grpc` port or the gRPC port annotation. For REST-only services such as the [experimental USD Search gateway](usd-search.md), it queries `GET /v1beta/services` on a port named `http` or `rest`, or the annotated REST port.

| Field | Type | Required here | Value and purpose |
| --- | --- | --- | --- |
| `config.kubeNamespace` | String or list | Yes | An empty string watches the release namespace. For [USD Search](usd-search.md#step-7-register-search-with-discovery-optional), watch both `storage-apis` and `usdsearch`. |
| `rbac.clusterWide` | Boolean | Yes | `false` creates a Role and RoleBinding in each watched namespace. |
| `discovery.omniverse.nvidia.com/enabled` | String | Yes | `"true"` opts the Service into discovery. |
| `discovery.omniverse.nvidia.com/visibility` | String | No | `internal` keeps an internal-only dependency out of the client catalog. |
| `discovery.omniverse.nvidia.com/grpc-port` | String | For an unnamed port | Decimal gRPC Service port, for example `"50001"` for Live Edit. |

From the repository root, install the release with your source image.

```bash
# Run in a Bash terminal.
helm upgrade --install auto-discovery-service \
  discovery/reference/discovery-service/operator/helm/auto-discovery-service \
  -n storage-apis -f "$VALUES/discovery.yaml" -f "$VALUES/images/discovery.yaml" --wait
kubectl -n storage-apis get service auto-discovery-service
```

Expect `STATUS: deployed` with ports 8080 and 8081. If the operator reports `Forbidden`, check its ServiceAccount and RoleBinding in `storage-apis`. Preserve [the ingress overlay](ingress.md#apply-protected-routes) on subsequent upgrades.

If a Service is not discovered, read the operator log with `kubectl -n storage-apis logs deployment/auto-discovery-service` and match the message.

| Log message | Cause | Fix |
| --- | --- | --- |
| `reconciliation failed` with a `Forbidden` error | The operator cannot list Services in a watched namespace. | Check `kubectl -n storage-apis get role,rolebinding auto-discovery-service.storage-apis`. Create a missing namespace, then upgrade the release. |
| `detected discovery annotation for <service> but no gRPC or REST port is defined in the service` | No port is named `grpc`, `http` or `rest`, and no port annotation is set. | Name the port or add the `grpc-port` annotation. |
| `ignoring annotation: not a valid port number` | A port annotation is not a decimal port. | Set a quoted decimal value such as `"50001"`. |
| `failed to query capabilities` | The target does not answer its Capabilities API on the resolved port. | Check the target's pods and port. The operator keeps the previous entry for that service. |

## Check both catalogs

Start only after the `auto-discovery-service` release from [Register services](#register-services) reports `STATUS: deployed`. Ports 28080 and 28081 must be free on your client.

Forward the internal and external listeners to unused loopback ports. Leave this terminal open.

```bash
# Run in a Bash terminal.
kubectl -n storage-apis port-forward --address 127.0.0.1 \
  service/auto-discovery-service 28080:8080 28081:8081
```

Wait for both `Forwarding from` messages. If kubectl reports `address already in use`, choose two other free ports and use them in the commands below. In another terminal at the repository root, run the [catalog conformance runner](../../../discovery/reference/discovery-service/operator/conformance/README.md).

```bash
# Run in a Bash terminal.
uv run --project discovery/reference/discovery-service/operator/conformance --locked \
  discovery-conformance --catalog-url http://127.0.0.1:28080/api/v2beta/services \
  --expect-service storage-service
curl -fsS http://127.0.0.1:28080/api/v2beta/services |
  jq -e '."schema-version" == 2 and any(.services[];
    .name == "storage-service" and any(.rest.endpoints[]?; .name == "fileobject"))'
curl -fsS http://127.0.0.1:28081/api/v2beta/services | jq '.services[].name'
```

Expect `PASS` for the catalog and `true` for the REST check. The service name is `storage-service`. The REST endpoint name is `fileobject`. The external catalog can be empty until [Ingress Access](ingress.md). Stop the forward with Ctrl+C.

The jq check reads these catalog fields. The full schema is in the [Discovery Catalog OpenAPI document](../../../discovery/reference/discovery-service/operator/openapi/discovery.openapi.yaml).

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `schema-version` | Integer | Yes | Always `2`. |
| `services` | Array of objects | Yes | One entry per discovered service. An empty array is valid. |
| `services[].name` | String | Yes | Service identifier, unique in the catalog. |
| `services[].capability_source` | String | Yes | `grpc` or `openapi`: the Capabilities API the entry was built from. |
| `services[].rest.url` | URI string | With `rest` | REST base URL. |
| `services[].rest.endpoints[].name` | String | With `rest` | REST resource name, for example `fileobject`. |
| `services[].rest.endpoints[].versions` | Object | With `rest` | Map from version, for example `v1beta`, to an object with an optional `path`. |
| `services[].grpc.url` | URI string | With `grpc` | gRPC target URL. `https` means TLS. |
| `services[].grpc.endpoints[].service` | String | With `grpc` | Fully qualified Protocol Buffers service name. |

The conformance runner exits `0` when the selected checks pass, `1` for a contract violation, `2` for a configuration or report error and `3` when a prerequisite is unavailable.

If the operator just started, allow a reconciliation cycle (30 seconds by default) and retry. For a missing service, check its annotation, namespace, gRPC port and [capabilities response](../../../skills/usd-content-workspace-expert/references/deploy-discovery.md#troubleshooting). Once the internal entry appears, [prepare Ingress Access](ingress.md).

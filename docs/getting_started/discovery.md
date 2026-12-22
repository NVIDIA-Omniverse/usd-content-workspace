<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Discovery API

Implement a service that tells Auto Discovery which APIs it offers. Auto Discovery is the Discovery operator: a component that runs in Kubernetes, queries annotated Services and publishes a catalog of their API versions and endpoints ([Discovery Service](full/discovery.md)). This page calls it the Auto Discovery operator.

The [v2beta contract](../../discovery/api/proto/nvidia/omniverse/discovery/capabilities/v2beta/capabilities_service.proto) defines `CapabilitiesService.ListServices`. The Auto Discovery operator calls this method on each registered backend. Clients read a separate HTTP catalog from the Auto Discovery operator.

| Term | Meaning |
| --- | --- |
| Registered backend | A Kubernetes Service with the annotation `discovery.omniverse.nvidia.com/enabled: "true"` in a watched namespace. |
| Named gRPC port | A Service port named `grpc`. Without one, the `discovery.omniverse.nvidia.com/grpc-port` annotation selects the gRPC port. |
| Catalog | The JSON document that the Auto Discovery operator serves to clients at `/api/v2beta/services`. |

The `/api/v2beta/services` catalog path requires Auto Discovery operator `1.2.0` or later, the release that added it ([operator changelog](../../discovery/reference/discovery-service/operator/CHANGELOG.md)). The operator in this repository serves it.

Implement v2beta, the current version. The [v2alpha contract](../../discovery/api/proto/nvidia/omniverse/discovery/capabilities/v2alpha/capabilities_service.proto) is deprecated and has the same messages. The operator in this repository calls v2beta first and falls back to v2alpha when a service answers `UNIMPLEMENTED`. The reference services in this repository still serve only v2alpha and register through that fallback. Auto Discovery 1.1.1, the release on NGC, calls only v2alpha; a service that must register with it also serves v2alpha.

## Build a Minimal Service

Before you begin, install [uv](https://docs.astral.sh/uv/), the Python package and project manager, and reserve loopback port 15061. This exercise uses the snapshot's [generated Python bindings](../../discovery/reference/discovery-service/operator/conformance/discovery_conformance/generated/) and its locked dependencies. It requires neither a cluster nor a registry account.

From the repository root, start the [example implementation](capabilities.py). It advertises exactly one working RPC service, itself.

```bash
# Run in a Bash terminal.
project=discovery/reference/discovery-service/operator/conformance
uv run --project "$project" --locked python docs/getting_started/capabilities.py
```

Wait for `Listening on 127.0.0.1:15061`. If you see `Failed to bind to address`, choose an unused port in a copy of the example and update the test target to match.

## Test the Implementation

Leave the server running. From the repository root in a second terminal, run the [conformance client](../../discovery/reference/discovery-service/operator/conformance/README.md) against the local gRPC endpoint.

```bash
# Run in a Bash terminal.
project=discovery/reference/discovery-service/operator/conformance
uv run --project "$project" --locked discovery-conformance \
  --grpc-target 127.0.0.1:15061 --plaintext-grpc
```

Expect exit code zero and `PASS capabilities.grpc.inventory: Complete inventory: 1 services.`. The example advertises the logical service `capabilities`. Use plaintext only for this loopback exercise. Stop the example with Ctrl+C. An `UNIMPLEMENTED` result means the endpoint does not serve the requested method and package. Compare your service descriptor with the [message definitions](../../discovery/api/proto/nvidia/omniverse/discovery/capabilities/v2beta/capabilities.proto).

| Field | Type | Required here | Meaning |
| --- | --- | --- | --- |
| `page_size` | Signed integer | No | Nonnegative requested page size; zero uses the server default. |
| `page_token` | String | No | Continuation token from a prior reply; empty starts the inventory. |
| `services[].service_name` | String | Yes | Logical API name, here `capabilities`. |
| `services[].grpc_services[].endpoints[].service_name` | String | For gRPC | Fully qualified name from the registered descriptor. |
| `services[].rest_services[].endpoints[].name` | String | No | REST resource name; empty falls back to the logical service name. |
| `services[].rest_services[].endpoints[].versions[].version` | String | For REST | Exact version identifier implemented by the backend. |
| `services[].rest_services[].endpoints[].versions[].url_detail.path` | String path | For REST | Implemented versioned REST path. |
| `next_page_token` | String | For more pages | Empty marks the final page. |

## Adapt It With an Agent

Use the example as a starting point in your own project. Before registering it, implement the actual business operations. A valid capabilities reply alone does not prove those operations work.

**Prompt**

```text
Copy the guide's capabilities example into a new project outside the
component directories. Register my implemented service in the same gRPC
server. Derive the advertised service names from the registered descriptors.
Test a page size of one, an invalid pagination token, and the final empty continuation.
Run Discovery conformance against the server. Call the advertised operation
directly. Show both results before proposing Kubernetes changes.
```

For Kubernetes, bind the new project to its pod interface on a private network. [Register it with the Auto Discovery operator](full/discovery.md#register-services), then repeat [Check the Catalog Separately](#check-the-catalog-separately) with your actual service name. If the service is missing, inspect the `discovery.omniverse.nvidia.com/enabled` annotation, the named gRPC port and the watched namespace.

## Check the Catalog Separately

Before testing a Kubernetes catalog, complete [service registration](full/discovery.md#register-services) and set `DISCOVERY_URL`:

| Variable | Type | Required | Meaning |
| --- | --- | --- | --- |
| `DISCOVERY_URL` | URL string | Yes | Client-reachable Discovery base URL, without the `/api/v2beta/services` catalog path. A private loopback port forward can use HTTP, for example `http://127.0.0.1:28080` from [Check both catalogs](full/discovery.md#check-both-catalogs); shared client access uses the HTTPS [authenticated ingress path](full/ingress.md). |

For a private development catalog without authentication, run this read-only check from the repository root:

```bash
# Run in a Bash terminal.
: "${DISCOVERY_URL:?Set the client-reachable Discovery base URL}"
curl -fsS "${DISCOVERY_URL%/}/api/v2beta/services"
```

The Auto Discovery operator also serves the identical response at the compatibility alias `/api/v2/services`; use it only for a Discovery service that returns `404 Not Found` for `/api/v2beta/services`. For an authenticated catalog, use the command with a private curl configuration file in [Prepare private client credentials](full/ingress.md#prepare-private-client-credentials) instead.

Expect `schema-version` 2 and the logical service you registered, with endpoints reachable from the client network. The [Discovery Catalog OpenAPI](../../discovery/reference/discovery-service/operator/openapi/discovery.openapi.yaml) defines the response schema, and the [catalog contract](../../discovery/reference/discovery-service/operator/docs/api/docs/discovery-catalog-api.md) describes it:

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `schema-version` | Integer | Yes | Always `2` for this catalog. |
| `services[]` | Array of objects | Yes | Discovered services; each `name` is unique. An empty array is valid. |
| `services[].name` | String | Yes | Identifier of the target service. |
| `services[].version` | String | No | Version of the target service software, not of its APIs; omitted when unknown. |
| `services[].capability_source` | String | Yes | `grpc` or `openapi`: the Capabilities API representation the entry was built from. |
| `services[].rest.url` | URL string | With `rest` | Absolute base URL for REST calls. |
| `services[].rest.endpoints[].name` | String | With `rest` | REST resource name, for example `fileobject`. |
| `services[].rest.endpoints[].versions` | Object | With `rest` | Map from version identifier, such as `v1beta`, to an object whose `path` is relative to `rest.url`. |
| `services[].grpc.url` | URL string | With `grpc` | Absolute gRPC target; `https` means TLS and `http` means plaintext. |
| `services[].grpc.endpoints[].service` | String | With `grpc` | Fully qualified Protocol Buffer service name. |

Call an advertised business operation to finish the check; the minimal capabilities example alone implements no storage operations.

| Exact Error or Failure | Recovery |
| --- | --- |
| `Invalid page request` | The minimal example rejects nonempty pagination tokens and negative page sizes; use a token returned by your paginated implementation. |
| `UNIMPLEMENTED` | Register the exact `v2beta` capabilities descriptor; do not confuse it with the HTTP catalog endpoint. |
| `Connection refused` | Check the example process, selected loopback port, or loopback port forward. |
| HTTP `401` on a shared catalog | Use the configured client token; auth-config remains public for sign-in bootstrap. |
| The runner with `--catalog-url "${DISCOVERY_URL%/}/api/v2beta/services" --expect-service <name>` reports `FAIL` for `catalog.inventory: Expected service names are missing.` | The catalog omits the implementation. Check its annotation, named gRPC port, namespace, and successful capabilities call using [Discovery troubleshooting](../../skills/usd-content-workspace-expert/references/deploy-discovery.md#troubleshooting). |

# Local process deployment (no Kubernetes)

> **Applies to:** Discovery, Storage, and Metadata run as ordinary processes on one machine · **Released:** no released artifact targets this mode; NGC ships charts and images for Kubernetes · **This repo's snapshot:** [v0.2 source table](versions-source-snapshot.md) · **Sources:** operator [`README.md`](../../../discovery/reference/discovery-service/operator/README.md) "Running Locally", [`config.rs`](../../../discovery/reference/discovery-service/operator/src/config.rs), [`static_discovery.rs`](../../../discovery/reference/discovery-service/operator/src/static_discovery.rs); Storage Service [`args.rs`](../../../storage/reference/storage-service/storage-service/src/args.rs); Storage Core [`docs/`](../../../storage/reference/storage-core/docs/); [`filesystem_example/README.md`](../../../storage/api/filesystem_example/README.md)

Use this path for a single developer or a workstation-local content service without Kubernetes, Helm or ingress. For cluster deployments see [local development](deploy-local-development.md) or the [production stack](deploy-production-stack.md). Clients still connect the normal way, through a Discovery URL and the canonical Storage and Metadata APIs, so you can repeat the same client checks on a cluster. Verify the advertised addresses, access controls and transfers again after changing environments.

It also shows that the services in this repository are **reference implementations**: a local process that serves the same contracts can stand in for all of them ([stack-replaceable-and-modular.md](stack-replaceable-and-modular.md)).

## What a local deployment must provide

However it is built, a local process deployment is correct when:

1. **Discovery** answers `GET /api/v2/services` with `schema-version: 2`, listing only services that are running, with URLs a client can reach (never `0.0.0.0`). Serve `/api/v1/services` (`schema-version: 1`) as well for clients that read only v1; Navigator 1.0.4 falls back to v1.
2. **Storage** implements the [wire versions](apis-storage.md) clients need. FileObject, FileFolder and Versioning include v1beta2. Capabilities v1alpha and v1beta both have `ListRoutes`. Copy, Move and CreateFolder exist in v1alpha and v1beta2.
3. **Metadata** uses `nvidia.omniverse.storage.metadata.v1alpha` and the separate `nvidia.omniverse.metadata.v1beta` or `.v1beta2` packages. Check the [location types](apis-metadata.md) for each version. Advertise only implemented services.
4. It passes the Storage API conformance suite for every operation it claims ([test-conformance.md](test-conformance.md)).

Record the API versions the processes implement in the version record ([versions-index.md](versions-index.md)); there is no chart version to read.

## Three ways to build it

| Way | Effort | Fits | Read |
| --- | --- | --- | --- |
| Run this repo's reference services as processes | Low | Trying the APIs; developing against the real Storage Service | [deploy-local-process-reference-services.md](deploy-local-process-reference-services.md) |
| Build a single local host from this repo's libraries and contracts | High | A durable workstation content service with local disk, versions, and metadata in one executable | [deploy-local-process-single-host.md](deploy-local-process-single-host.md) |
| Put a static Discovery catalog in front of any storage process | Lowest | A storage process that cannot answer the Discovery capabilities call | [local-process/reference-services.md#static-catalog](deploy-local-process-reference-services.md#static-catalog) |

Validation for all three: [deploy-local-process-validate.md](deploy-local-process-validate.md).

## Build and verify a local deployment

For one executable, use [Build an Executable](../../../docs/getting_started/local.md) and the [single-host design](deploy-local-process-single-host.md). This is a new project outside the imported component directories. For existing binaries, use [reference processes](deploy-local-process-reference-services.md). A static catalog only publishes addresses.

1. Record the checkout revision, required wire packages and chosen listeners. Check [prerequisites](../../../docs/getting_started/local.md#before-you-begin) and reserve unused ports. Explain the commands unless the caller requests execution.
2. Preserve existing configuration, mounts, connection IDs, database, journals and keys. Confirm the intended state directory before using it. Start tests in a new, empty managed folder outside the checkout. Never initialize a store over ordinary user files.
3. For a new host, implement Discovery and bindings, then versioned file storage, then persistent metadata. Keep the handlers separate from the backend. Add S3 or a UI only if needed. Live Edit is independent.
4. Keep listeners private as described below. [Validate with disposable data](deploy-local-process-validate.md). Check reachable catalog entries, byte and version comparisons, metadata through each advertised API, restart persistence and conformance. Stop on a failed check and retest before proceeding.
5. For an authorized restart, identify the process and binary first. Preserve state and use read-only checks on the real instance. Never stop an unrelated process or overwrite saved data.

Report the revision, executable or per-process commands, state and log paths, Discovery URL, REST and gRPC addresses and transport. Separate observed results from skipped checks, simulated backends and untested platforms. Verify the running binary and any claimed startup configuration.

## Connect clients

```bash
curl -fsS http://127.0.0.1:<discovery-port>/api/v2/services | jq .
```

In Kit 110.2 or later, select **Content Browser > Omniverse Storage > Add Omniverse Storage**. Enter the base URL and select **Add**. Navigator takes the same Discovery URL ([deploy-navigator.md](deploy-navigator.md)). Keep the unauthenticated workstation example on loopback. Before connecting from another machine, configure TLS and authentication and advertise a reachable host address.

## Security

- **Keep it on loopback** unless other machines must connect. Local processes in this mode usually run without authentication, so any client that can reach the port can read and change content.
- Not every process can bind loopback. The Storage Service can: set `rest.addr`, `grpc.addr`, and `grpc_probe_service.addr` to `127.0.0.1` (all default to `0.0.0.0`). The Auto Discovery operator always binds `0.0.0.0` on both ports ([`main.rs`](../../../discovery/reference/discovery-service/operator/src/main.rs)), and the Python filesystem example binds every interface for REST and gRPC. Keep those off the LAN with a host firewall, or run them in a container that publishes ports only on `127.0.0.1`. Advertise loopback URLs in Discovery.
- Binding to a LAN interface does not add TLS. To share beyond one workstation, put the processes behind a TLS-terminating proxy that validates tokens, or move to a cluster deployment with the Envoy auth extension ([stack-security.md](stack-security.md)).
- Do not advertise an authentication provider that is not configured; clients will try to sign in against it.
- Keep backend credentials in the platform's credential store or environment, never in shared config files or in URLs.
- Back up metadata consistently: stop the process, or use the database's own backup tool. Copying only the main file of a running SQLite WAL database is not a consistent backup.

## Moving to a cluster

In the Content Browser, add the cluster's Discovery URL. Content and metadata do not move by themselves; copy content through the Storage API and re-create metadata through the Metadata API. Then grow the deployment as needed ([stack-choosing.md](stack-choosing.md)).

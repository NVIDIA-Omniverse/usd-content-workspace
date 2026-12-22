# Run the reference services as local processes

> **Applies to:** Auto Discovery operator, Storage Service, Python filesystem example · **Released:** not a released mode · **This repo's snapshot:** [v0.2 source table](versions-source-snapshot.md) · **Sources:** operator [`README.md`](../../../discovery/reference/discovery-service/operator/README.md), [`config.rs`](../../../discovery/reference/discovery-service/operator/src/config.rs), [`static_discovery.rs`](../../../discovery/reference/discovery-service/operator/src/static_discovery.rs); Storage Service [`args.rs`](../../../storage/reference/storage-service/storage-service/src/args.rs), [`README.md`](../../../storage/reference/storage-service/README.md); [`filesystem_example/README.md`](../../../storage/api/filesystem_example/README.md); [Discovery Catalog API](../../../discovery/reference/discovery-service/operator/docs/api/docs/discovery-catalog-api.md)

Back to [local process deployment](deploy-local-process.md).

## Discovery: the operator in static-endpoint mode

The Auto Discovery operator can skip Kubernetes and poll fixed endpoints. Build it in [`discovery/reference/discovery-service/operator`](../../../discovery/reference/discovery-service/operator/) with `cargo build --release --locked`. The operator listens on all interfaces on ports 8080 and 8081. Use an isolated host or network namespace and block inbound LAN access before starting it. After the Storage process below is ready, run this from the operator directory in the same network namespace.

```bash
./target/release/auto-discovery-service \
  --static-endpoint 'storage=http://127.0.0.1:8012#http://127.0.0.1:8011'
```

- Format: `NAME=GRPC_URL` or `NAME=GRPC_URL#REST_URL`. For a REST-only Discovery capabilities target use `NAME=#REST_URL` (`GET /v1beta/services`). Repeat the flag, or set `STATIC_ENDPOINTS` to a comma-separated list.
- The operator calls `nvidia.omniverse.discovery.capabilities.v2beta.CapabilitiesService/ListServices` on each gRPC URL, retries on the deprecated `v2alpha` method only when the first page returns `UNIMPLEMENTED`, and re-queries periodically.
- It serves the internal API on 8080 and the external API on 8081 by default: `curl http://127.0.0.1:8081/api/v2beta/services` (`/api/v2/services` is an alias with the same body).

A gRPC target must implement the **Discovery** capabilities service, v2beta or v2alpha. The Storage Service implements v2alpha (`storage-service/src/api/discovery/`), which the operator accepts with a deprecation warning. The Python filesystem example serves only the **Storage** capabilities services (`storage.capabilities.v1alpha` and `v1beta`), so the operator cannot query it and leaves it out of the catalog. Put a [static catalog](#static-catalog) in front of it instead, or add the Discovery capabilities service to it (v2beta for new code).

The operator serves `/api/v1/services` (and `/api/v1alpha/services`) as well as `/api/v2beta/services` and `/api/v2/services`, for clients that read only the v1 catalog.

## Storage: the Python filesystem example

The simplest local storage process. It serves REST on 8011 and gRPC on 50051 by default (`--http-port`, `--grpc-port`), addresses content under the base URI `file-storage://fileservice` by default (`FILESERVICE_SERVER_BASE_URI`), and keeps files, versions, and generic metadata on local disk. Use the checked-in Python stubs and [package the adapter](../../../docs/getting_started/developer/get-started.md). Use it for learning and adapter development, not for shared or durable content.

## Storage and Metadata: the Storage Service as a process

The Rust Storage Service reads a **TOML file** with `--config-file <path>` or `STORAGE_SERVICE_CONFIG_FILE`. Supply inline TOML with `STORAGE_SERVICE_CONFIG_TOML` or inline JSON with `--config-json` or `STORAGE_SERVICE_CONFIG_JSON`. [Process defaults](../../../storage/reference/storage-service/storage-service/src/config.rs) are REST 8011 and gRPC 8012. The chart reverses those ports. In Kubernetes the chart renders that TOML into a ConfigMap and passes it through `STORAGE_SERVICE_CONFIG_TOML`. Outside a cluster:

- It needs an S3-compatible or Azure Blob backend; it has no local-filesystem backend. A local S3-compatible server works for development.
- A metadata database (for example PostgreSQL) is optional: the `metadata` section of the configuration is optional, and without it the Metadata APIs are not served. Add one when clients need metadata.
- Its listeners default to `0.0.0.0`; set `rest.addr`, `grpc.addr`, and `grpc_probe_service.addr` to `127.0.0.1` for a loopback-only process.
- No standalone TOML reference is published; [`docs/helm/`](../../../storage/reference/storage-service/docs/helm/) documents settings by Helm key. Render the chart for your values, copy the generated `storage-service` ConfigMap TOML, and replace in-cluster hostnames and Secret-mounted paths with local ones.
- Run once with `--bootstrap-only` to apply metadata migrations, then start it normally.
- It serves `storage.metadata.v1alpha`, `metadata.v1beta` and `metadata.v1beta2` from its metadata backend, so Storage Service plus the operator gives Discovery, Storage, and Metadata.
- The Storage Service README refers to `scripts/local-bootstrap.sh` and `local-teardown.sh` for its test dependencies; they are not in this snapshot.

### Run the Rust service with an existing local S3 endpoint

Use a disposable bucket named `privatebucket` on an S3-compatible server at `http://127.0.0.1:9000` in the same isolated network. Match the region, bucket address and endpoint URL to the actual server. Save this minimal TOML outside the checkout. Set `STORAGE_TOML` to its absolute path and supply `LOCAL_S3_KEY` and `LOCAL_S3_SECRET` through the process environment. Preserve the literal variable references in the file. This example omits Metadata.

```toml
[rest]
addr = "127.0.0.1"
port = 8011

[grpc]
addr = "127.0.0.1"
port = 8012

[grpc_probe_service]
addr = "127.0.0.1"

[storage.s3]
allow_unconfigured_endpoints = false

[storage.s3.endpoints."http://127.0.0.1:9000/privatebucket"]
region = "us-east-1"
endpoint_url = "http://127.0.0.1:9000"
addressing_style = "path"
credentials.access_key.access_key_id = "${LOCAL_S3_KEY}"
credentials.access_key.secret_access_key = "${LOCAL_S3_SECRET}"
```

From the repository root, build with the [pinned Rust toolchain](../../../storage/reference/storage-service/rust-toolchain.toml), a native compiler and linker, pkg-config and OpenSSL development headers. If you enable Metadata, configure PostgreSQL and add the endpoint's `metadata_backend` binding before bootstrapping. Use the [Storage chart](../../../storage/reference/storage-service/helm/) to generate the matching TOML as described above.

```bash
(
  set -eu
  cd storage/reference/storage-service
  cargo build --release --locked --bin storage-service
  ./target/release/storage-service --config-file "${STORAGE_TOML:?}" --bootstrap-only
  ./target/release/storage-service --config-file "$STORAGE_TOML"
)
```

Start the [operator](#discovery-the-operator-in-static-endpoint-mode) in a second terminal. Check the external catalog and compare a new object byte for byte. Only run the write against the disposable bucket.

```bash
(
  set -euo pipefail
  curl -fsS http://127.0.0.1:8081/api/v2beta/services |
    jq -e '."schema-version" == 2 and any(.services[];
      .name == "storage" and .rest.url == "http://127.0.0.1:8011" and
      .grpc.url == "http://127.0.0.1:8012" and any(.rest.endpoints[]?; .name == "fileobject"))'
  stage=$(mktemp)
  trap 'rm -f "$stage"' EXIT
  printf '#usda 1.0\n\ndef Cube "Demo" {}\n' > "$stage"
  address="http://127.0.0.1:9000/privatebucket/$(basename "$stage").usda"
  encoded=$(jq -rn --arg address "$address" '$address | @uri')
  url="http://127.0.0.1:8011/v1beta/fileobject/by-address/$encoded"
  curl -fsS -X PUT "$url?data_object_size=30&upload_preference=body&fail_if_exists=true" \
    -H 'Content-Type: application/octet-stream' --data-binary "@$stage" -o /dev/null
  curl -fsS "$url" | cmp - "$stage"
  printf 'PASS Storage v1beta %s\n' "$address"
)
```

For Metadata, use the [lab's v1beta requests](../../../docs/getting_started/full/lab/verify.sh) with the returned resource address and local gRPC port 8012. Write `review=ready`, read it back, then restart the services against the same bucket and database and repeat both reads. Stop only the processes you started.

## Static catalog

For the Python filesystem example, serve a fixed [v2 catalog](../../../discovery/reference/discovery-service/operator/docs/api/docs/discovery-catalog-api.md) at `/api/v2/services`. Give Navigator the catalog server's base URL. The operator's `--static-endpoint` mode still probes Discovery capabilities, which this example lacks. For the MicroK8s chart, use the [v1 catalog check](../../../docs/getting_started/developer/deploy-the-stack.md#verify-the-connection). Navigator falls back to `/api/v1/services` if the v2 probe fails.

For the example's default REST listener, use this `rest` object inside a v2 service entry. Adjust the URL for the port the client can reach.

```json
{
  "url": "http://127.0.0.1:8011",
  "endpoints": [
    {"name": "filefolder",   "versions": {"v1alpha": {"path": "/v1alpha"}}},
    {"name": "fileobject",   "versions": {"v1alpha": {"path": "/v1alpha"}}},
    {"name": "versioning",   "versions": {"v1alpha": {"path": "/v1alpha"}}},
    {"name": "capabilities", "versions": {"v1alpha": {"path": "/v1alpha"}}}
  ]
}
```

[Navigator](../../../examples/navigator-ui/src/hooks/useServiceApi.ts) joins `rest.url` with the **version prefix**. Its [folder client](../../../examples/navigator-ui/src/services/storage/fileFolderService.ts) then appends `filefolder/list/…`. Check for `/v1alpha/filefolder/list/…` in the browser. A repeated `filefolder/filefolder` means the catalog already included the resource name. See the [workstation checks](../../../docs/getting_started/local.md#build-storage-navigator-locally).

Advertise only implemented versions and reachable services. For gRPC, list fully qualified service names. Update static entries when listeners change. To mirror the operator's additional catalog URL, serve the same v2 document at `/api/v2beta/services`.

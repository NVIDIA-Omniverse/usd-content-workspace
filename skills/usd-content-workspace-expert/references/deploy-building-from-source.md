# Building images, binaries, and charts from this repository

> **Applies to:** every component with a Dockerfile or Helm chart in this repository · **Released:** not applicable; released images come from NGC ([deploy-artifact-access.md](deploy-artifact-access.md)) · **This repo's snapshot:** [v0.2 source table](versions-source-snapshot.md) · **Sources:** component Dockerfiles and READMEs linked below; [`.github/workflows/`](../../../.github/workflows/); [`.dockerignore`](../../../.dockerignore); [`IMPORT_STATUS.md`](../../../IMPORT_STATUS.md); notification `BUILDING.md` files

For the [v0.2 source deployment](../../../docs/getting_started/deploy.md), follow the [build guide](../../../docs/getting_started/full/build.md) and [image helper](../../../docs/getting_started/full/images.sh) from the repository root. For a workstation use the [process guide](deploy-local-process.md) or [MicroK8s adapter](../../../docs/getting_started/dev-cluster.md).

1. Check the [Linux AMD64 build host](../../../docs/getting_started/full/build.md#prepare-the-build-host), Docker context, free space and checkout status. Use a disposable clone, keep secrets outside the root context and record the revision, target cluster and test prefix.
2. Set `TAG`, `IMAGE_PREFIX` and `IMAGES` as documented. Build and inspect `storage-service` and `auto-discovery-service` first, then the [selected targets](../../README.md#service-builds-configuration-and-apis). Record each image ID and architecture. The helper uses Buildx with `--load`. The manual examples below show contexts and need `--load` for builders without a local image store.
3. Generate overrides with the helper's `values` action in a private `VALUES` directory. Keep both thumbnail repositories on one tag. [Live Edit](../../../docs/getting_started/full/live-edit.md#build-the-companion) uses its own checkout and `LIVE_TAG`. [USD Search](../../../docs/getting_started/full/usd-search.md) has a separate chart.
4. [Check all charts](../../../docs/getting_started/full/build.md#check-all-charts-without-deploying) with the pinned ovlive checkout and all overrides, or lint and template just the selected releases. Check rendered hosts, tags, Secret references and policy scope. Rendering cannot verify a running cluster. Push only to an authorized registry. Use [the lab](../../../docs/getting_started/full/lab.md) for an isolated kind load.

For [private registry pull failures](../../../docs/getting_started/full/build.md#check-a-private-storage-image), use an actual namespaced Secret name. For example, set the Storage chart’s `image.pullSecrets` list to `[{name: registry-pull}]` if the existing Secret is named `registry-pull`. Confirm the rendered pod and preserve active protection and event overlays before retrying.

## Rules that apply to every build

- **Build context.** Several Rust workspaces have path dependencies outside their directory, so their images build with the **repository root** as context and `-f <component Dockerfile>`. Others build from their own directory. The table says which. The root [`.dockerignore`](../../../.dockerignore) keeps the root context small and must not exclude `storage/reference/externals/azure-sdk`.
- **Toolchains are per component.** Each Rust workspace has its own `rust-toolchain.toml`; rustup honors it. CI deliberately does not pin a central toolchain ([`rust-check.yml`](../../../.github/workflows/rust-check.yml)).
- **BuildKit.** Dockerfiles use `RUN --mount=type=cache` and, for the web apps, `--mount=type=secret`. Use `docker buildx build` or Docker with BuildKit enabled.
- **Third-party source archives.** Rust images include `vendor.tar.bz2` (from `cargo vendor`) as an open-source compliance artifact. Do not remove it to save space.
- **Many snapshot charts carry `0.0.0`.** `Chart.yaml` `version` and `appVersion` are placeholders. Package with real versions and set `image.tag` explicitly:

  ```bash
  helm package storage/reference/storage-service/helm --version 1.2.4-custom.1 --app-version 1.2.4-custom.1 -d ./dist
  ```

  The Storage chart's image is `repository:tag` with no `appVersion` fallback; its default tag is `"0.0.0"`.
- **Pushing.** Tag for your registry (`<registry>/<org>/<image>:<tag>`), push with your registry credentials, and override `image.repository`/`image.tag` and pull secrets in values. Do not push to `nvcr.io/nvidia/omniverse`.

## Component matrix

| Component | Dockerfile | Context | Builder / toolchain | Runtime base | CI image build |
| --- | --- | --- | --- | --- | --- |
| Storage Service | [`storage/reference/storage-service/Dockerfile`](../../../storage/reference/storage-service/Dockerfile) | repo root | `rust:1.96.1-bookworm` (toolchain 1.96.1); `python:3.13.12-slim` for attributions; protoc vendored | `nvcr.io/nvidia/distroless/cc:v4.2.6`, user `nvs` | yes ([`storage-service.yml`](../../../.github/workflows/storage-service.yml)) |
| Auto Discovery operator | [`discovery/reference/discovery-service/operator/Dockerfile`](../../../discovery/reference/discovery-service/operator/Dockerfile) | operator dir | `rust:1.97-bookworm` + `protobuf-compiler` (toolchain 1.97.0) | `nvcr.io/nvidia/distroless/cc:v4.2.6`, UID 1000; exposes 8080, 8081 | public-build |
| Operator mock capabilities | [`Dockerfile.mock`](../../../discovery/reference/discovery-service/operator/Dockerfile.mock) | operator dir | `rust:1.97-bookworm` | distroless cc v4.2.6; 50051 | no |
| Legacy Discovery | none (Helm chart over an nginx image) | — | — | snapshot default `nginx:1.31`; released profile `simple-nginx` 1.1.0 | no |
| Permission Service | [`permissions/reference/permission-service/docker/Dockerfile`](../../../permissions/reference/permission-service/docker/Dockerfile) | component dir | `rust:1.91` (toolchain 1.91.0) | `nvcr.io/nvidia/distroless/cc:v4.2.6`, UID 1000; 3000, 3010 | yes |
| Envoy auth extension | [`permissions/reference/envoy-auth-extension/docker/envoy-auth-extension.Dockerfile`](../../../permissions/reference/envoy-auth-extension/docker/envoy-auth-extension.Dockerfile) | component dir (first-party crates vendored under `vendor/`) | `rust:1.97` + protoc (toolchain 1.97); copies committed `ATTRIBUTIONS.md` | `nvcr.io/nvidia/distroless/cc:v4.2.6`; 50051 | yes |
| User Info Service | [`user-identity/reference/microsoft-graph-userinfo-service/Dockerfile`](../../../user-identity/reference/microsoft-graph-userinfo-service/Dockerfile) | component dir | `rust:1.91-bookworm` + protoc (toolchain 1.91) | distroless cc v4.2.1, UID 1000; 8080, 50051 | public-build |
| Thumbnail Service (`server`, `task-worker` targets) | [`thumbnails/reference/thumbnail-service/docker/Dockerfile`](../../../thumbnails/reference/thumbnail-service/docker/Dockerfile) | component dir | `rust:1.94` (toolchain 1.94); generated protobuf code committed, no protoc | distroless cc v4.2.2; server 3000, 50051; worker 8080 | yes, both targets |
| Event Aggregation / Event Consumer | `notifications/reference/<service>/Dockerfile` | service dir plus named context `common` | `python:3.14.10-slim`, uv | `nvcr.io/nvidia/distroless/python:3.14-v4.2.1`, user `nvs` | public-build |
| Storage Navigator UI | [`examples/navigator-ui/Dockerfile`](../../../examples/navigator-ui/Dockerfile) | component dir | `node:22-alpine`, `APP_VERSION`, optional npmrc secret | `SERVE_IMAGE` defaults to `nvcr.io/nvidia/omniverse/simple-nginx:1.1.8`, user `nvs` | public-build |
| Permission UI | [`permissions/reference/permission-ui/Dockerfile`](../../../permissions/reference/permission-ui/Dockerfile) | component dir | `node:22-alpine`, optional npmrc secret | `nvcr.io/nvidia/omniverse/simple-nginx:1.1.8` | public-build |
| Python filesystem example | [`storage/api/filesystem_example/Dockerfile`](../../../storage/api/filesystem_example/Dockerfile) | component dir, after `uv build --wheel` | Python wheel | `python:3.10-slim` | no |

Conformance and smoke-test images (`Dockerfile.conformance-test`, `Dockerfile.smoke-test`, `conformance/Dockerfile`) belong to the test references: [test-conformance.md](test-conformance.md).

Rust workspaces without images: Storage Core (no `rust-toolchain.toml`; `rust-version` 1.91.1; CI in [`storage-core.yml`](../../../.github/workflows/storage-core.yml)), observability libraries (toolchain 1.91.0; tests need `cargo nextest`, see [`observability.yml`](../../../.github/workflows/observability.yml)), URL normalizer 0.1.0, and the vendored Azure SDK fork (toolchain 1.88.0, used only as a path dependency).

## Commands

### Storage Service

```bash
# from the repository root
(cd storage/reference/storage-service && cargo metadata --format-version 1 > /dev/null)
docker buildx build -f storage/reference/storage-service/Dockerfile \
  --build-arg COMPONENT_DIR=storage/reference/storage-service -t <registry>/storage-service:<tag> .
```

Run the `cargo metadata` step first. The Dockerfile bind-mounts the source **read-only** and vendors with `cargo vendor --locked`, so the image build cannot update `Cargo.lock`. Inspect the lockfile diff after local path resolution. CI runs the same step ([`docker-image.yml`](../../../.github/workflows/docker-image.yml) "Reconcile the published lockfile"). Keep generated changes in the disposable clone.

Path dependencies: `storage/reference/storage-core`, `storage/reference/externals/azure-sdk`, `common/url-normalizer`. A change to any of them can break the image. CI disk notes: the release build plus `cargo vendor` does not fit in the roughly 14 GB a hosted runner leaves free, so CI first frees about 25 GB ([`docker-image.yml`](../../../.github/workflows/docker-image.yml)).

### Auto Discovery operator

```bash
cd discovery/reference/discovery-service/operator
cargo build --release --locked            # needs protoc on PATH
docker buildx build -t <registry>/auto-discovery-service:<tag> .
```

`discovery-protos/` is a plain directory in this snapshot (the README's `git submodule update --init` applies to the source project). The README's attribution step names `tools/generate_attributions.py`, which is not in this snapshot.

### Permission Service, Envoy auth extension, Thumbnail Service

```bash
docker buildx build -f permissions/reference/permission-service/docker/Dockerfile -t <registry>/permission-service:<tag> permissions/reference/permission-service
(cd permissions/reference/envoy-auth-extension && \
  docker buildx build -f docker/envoy-auth-extension.Dockerfile -t <registry>/envoy-auth-extension:<tag> .)
docker buildx build -f thumbnails/reference/thumbnail-service/docker/Dockerfile --target server      -t <registry>/thumbnail-service:<tag> thumbnails/reference/thumbnail-service
docker buildx build -f thumbnails/reference/thumbnail-service/docker/Dockerfile --target task-worker -t <registry>/thumbnail-task-worker:<tag> thumbnails/reference/thumbnail-service
```

All from the repository root. Details and configuration: [deploy-permissions-and-auth.md](deploy-permissions-and-auth.md), [deploy-thumbnails.md](deploy-thumbnails.md).

### User Info Service

```bash
cd user-identity/reference/microsoft-graph-userinfo-service
docker buildx build -t <registry>/microsoft-graph-userinfo-service:<tag> .
```

See [deploy-userinfo.md](deploy-userinfo.md).

### Event Aggregation and Event Consumer

Each service now publishes its `uv.lock`, resolved from public PyPI. Build the image from the service directory with BuildKit, passing the shared library as a named context:

```bash
cd notifications/reference/event-consumer-service   # or event-aggregation-service
docker build --build-context common=../common -t <registry>/event-consumer-service:<tag> .
```

Both locks record `notification-common` 8.3.1, the version in `../common`. The image exports the lock with `uv export --locked`, so a lock out of date with `pyproject.toml` or `../common` fails the build. For a process run, `uv sync` (or `uv sync --locked`) and `OMNI_EVENTS_PRINCIPAL_SOURCE=disabled uv run start` for a tokenless local run only (`BUILDING.md`). See [deploy-notifications.md](deploy-notifications.md).

### Storage Navigator UI and Permission UI

```bash
docker buildx build --build-arg APP_VERSION=<version> -t <registry>/storage-navigator:<tag> examples/navigator-ui
docker buildx build -t <registry>/permission-ui:<tag> permissions/reference/permission-ui
```

Notes:

- Both frontend builds use simple-nginx 1.1.8 by default. Navigator allows a compatible replacement through `SERVE_IMAGE` and `SERVE_USER`. The Helm chart mounts the runtime configuration.
- `@omniverse/storage-permission-ui` is an optional dependency declared as `file:../../permissions/reference/storage-permission-ui`. For a local build, build the library first (`npm ci && npm run build:lib` in that directory), then run `npm ci` in `examples/navigator-ui`; its `.npmrc` sets `install-links=true` ([README](../../../examples/navigator-ui/README.md)). A Docker build from the component directory cannot see that path, so the image gets the build stub and no permission panel.

Never bake `.npmrc` into an image layer; pass it only as a BuildKit secret.

### Python filesystem example

```bash
cd storage/api/filesystem_example
uv build --python 3.12 --wheel --out-dir dist
docker buildx build -t <registry>/filesystem-storage-service:<tag> .
```

See [deploy-local-development-filesystem-example-stack.md](deploy-local-development-filesystem-example-stack.md#containerize).

## Private-registry and internal-only dependencies

From [`IMPORT_STATUS.md`](../../../IMPORT_STATUS.md) and the files themselves:

| Dependency | Where | Effect |
| --- | --- | --- |
| `@omniverse` npm scope | Storage Permission UI publishing; Navigator installs the package from in-repo source | publishing only |
| `pb.api.nvidia.com` Buf registry | The Permission Service's `buf.yaml` and proto-crate `buf.gen.yaml` files. Discovery, notification and thumbnail protos now depend only on public `buf.build` modules, and the Thumbnail Service regenerates its bindings from the in-repo protos | `buf` lint/generate against these modules needs access; normal Rust builds use committed or vendored protos |
| Internal `[[tool.uv.index]]` entries | removed from published notification packages | `uv sync` resolves from PyPI |

Check access to each Dockerfile base image. [Public build CI](../../../.github/workflows/public-build.yml) and the [image workflow](../../../.github/workflows/docker-image.yml) support authenticated NGC pulls. Report a denied pull separately from a compiler failure.

## What CI checks here

| Workflow | Checks |
| --- | --- |
| [`storage-service.yml`](../../../.github/workflows/storage-service.yml) | `cargo check`, lib unit tests (with Postgres and Valkey service containers), image build and health check |
| [`storage-core.yml`](../../../.github/workflows/storage-core.yml) | check, tests excluding integration tests |
| [`permission-service.yml`](../../../.github/workflows/permission-service.yml), [`envoy-auth-extension.yml`](../../../.github/workflows/envoy-auth-extension.yml) | check, tests, image build and health check |
| [`thumbnail-service.yml`](../../../.github/workflows/thumbnail-service.yml) | check, tests (smoke/conformance crates excluded), both image targets; health check of the `server` image |
| [`microsoft-graph-userinfo-service.yml`](../../../.github/workflows/microsoft-graph-userinfo-service.yml), [`observability.yml`](../../../.github/workflows/observability.yml) | check, tests |
| [`public-build.yml`](../../../.github/workflows/public-build.yml) | everything else: the Auto Discovery operator, Python packages, Navigator UI/CLI, Permission UI, Helm charts, and the remaining images; health checks of the Auto Discovery, notifications, User Info, Navigator UI and Permission UI images |

Images are never pushed from CI. A green image build proves only that the Dockerfile and its sources produce an image. The health check also starts the image with the minimum configuration it needs, plus RabbitMQ for the notifications services and a stand-in storage gRPC endpoint for the thumbnail server, and probes the endpoints its Helm chart probes ([`.github/health/`](../../../.github/health/)). It does not exercise storage backends, authentication, or the APIs themselves; the conformance suites cover those.

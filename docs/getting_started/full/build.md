<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Build the service images

Use this route to build the reference services from your checkout. Check the [service versions](../../overview/service_versions.md) for this checkout and start with Storage and Auto Discovery. Complete [Requirements](requirements.md) before publishing images to the registry your Kubernetes nodes use.

## Prepare the build host

Use a Linux x86-64 host with Bash, Git, Docker Engine with Buildx, rustup, Helm 3 for the chart checks, and access to public image and package registries. Buildx is the Docker CLI plugin that runs `docker buildx build`; the image helper uses it with `--load`. rustup installs the Rust toolchain that each Rust component selects in its `rust-toolchain.toml`. The notification Dockerfiles target Linux AMD64. On a Mac, you can use an agent connected to this Linux host. Do not assume a native Apple Silicon image will run on your cluster.

Start in a **fresh, disposable checkout** of the revision that contains this guide. If `docs/getting_started/full/images.sh` or `permissions/reference/envoy-auth-extension/docker/envoy-auth-extension.Dockerfile` is missing, check your revision before building. Earlier releases use different build inputs. Keep overrides, credentials, kubeconfig files and generated test data outside it. The Storage build sends the repository root to Docker. Cargo, the Rust package manager, resolves local path dependencies in its lockfile before Docker mounts the source read-only. Check that change with `git diff -- storage/reference/storage-service/Cargo.lock`. Keep any unrelated changes out of the build.

1. Check the host:

   ```bash
   # Run in a Bash terminal.
   git rev-parse --show-toplevel
   git status --short
   docker version
   docker buildx version
   docker system df
   helm version --short
   (cd storage/reference/storage-service && cargo --version)
   ```

   **Expected result.** The repository root, an empty status, a Docker server version, a Buildx version, a Helm `v3` version and the toolchain selected by [Storage](../../../storage/reference/storage-service/rust-toolchain.toml).

2. Set the build variables in the same shell:

   ```bash
   # Run in a Bash terminal.
   export TAG=$(git rev-parse --short=12 HEAD)
   export IMAGE_PREFIX=workspace-local
   export IMAGES=docs/getting_started/full/images.sh
   ```

   **Expected result.** `echo "$IMAGE_PREFIX/storage-service:$TAG"` prints `workspace-local/storage-service:` followed by 12 hexadecimal characters.

Rust builds package third-party sources. Allow at least 60 GiB free on the build host for the full exercise, including Docker layers, the local cluster and compiler caches. Actual usage depends on the cache and selected targets. If the Docker data volume has less than 60 GiB free, build one target at a time; otherwise build each group in one command. See [Build and load images](troubleshooting.md#build-and-load-images) for build failures.

## Build the first pair

Run from the repository root in the same Bash shell. The [image helper](images.sh) stops on the first failed command. It loads each build into the local Docker engine.

```bash
# Run in a Bash terminal.
core=(storage-service auto-discovery-service)
bash "$IMAGES" build "${core[@]}"
bash "$IMAGES" inspect "${core[@]}"
```

Expect a distinct `sha256:` image ID and `amd64` for each name. Save these with the revision. Build the remaining images for your deployment. If you came from the optional kind lab, return to [Before you begin in Test the core on kind](lab.md#before-you-begin) with these two images; otherwise continue with [Build the rest of the workspace](#build-the-rest-of-the-workspace).

| Symptom | Cause | Fix |
| --- | --- | --- |
| `Run from the workspace root` | The shell is not at the repository root. | `cd` to the output of `git rev-parse --show-toplevel` and rerun. |
| `IMAGE_PREFIX: Set IMAGE_PREFIX to a repository prefix without a trailing slash` or `TAG: Set TAG to your source revision` | The exports from [Prepare the build host](#prepare-the-build-host) are missing in this shell. | Run the exports again. |
| `Unknown image:` followed by a name | The name is not one of the helper's targets. | Use a name from the build input table below. |
| `failed to read dockerfile: open Dockerfile: no such file or directory` or `No space left on device` | Docker cannot see the checkout, or the Docker data volume is full. | Follow [Build and load images](troubleshooting.md#build-and-load-images). |

## Build the rest of the workspace

With the same environment and revision, select the names you need. The [component map](../../overview/components.md) describes each component. Both thumbnail targets share a build stage. Metadata runs in Storage. The [static Discovery chart](../../../discovery/reference/discovery-service/chart/), the legacy chart that serves a fixed catalog, uses nginx and needs no Rust image.

```bash
# Run in a Bash terminal.
extra=(envoy-auth-extension microsoft-graph-userinfo-service permission-service
       event-aggregation-service event-consumer-service thumbnail-service
       thumbnail-task-worker storage-navigator permission-ui)
bash "$IMAGES" build "${extra[@]}"
bash "$IMAGES" inspect "${extra[@]}"
```

Expect nine image IDs. To retry a failed target, pass only its name to `build`, then inspect all selected names again. [Live Edit](live-edit.md) uses a separate tag and the public [ovlive](https://github.com/NVIDIA-Omniverse/ovlive) companion repository, which holds the Live Edit server and chart.

The `values` action writes each image override to the file in the last column, under `$VALUES/images/`.

| Image | Build input | What the helper supplies | Override file |
| --- | --- | --- | --- |
| `storage-service` | [Storage Service Dockerfile](../../../storage/reference/storage-service/Dockerfile) | Repository root context and `COMPONENT_DIR=storage/reference/storage-service` | `storage.yaml` |
| `auto-discovery-service` | [Auto Discovery operator](../../../discovery/reference/discovery-service/operator/Dockerfile), the service that queries annotated Kubernetes Services and publishes the catalog | Operator directory with its bundled protos | `discovery.yaml` |
| `envoy-auth-extension`, `permission-service` | [Envoy auth extension Docker files](../../../permissions/reference/envoy-auth-extension/docker/), [Permission Service Dockerfile](../../../permissions/reference/permission-service/docker/Dockerfile) | Each component directory and its Dockerfile under `docker/` | `auth.yaml`, `permissions.yaml` |
| `microsoft-graph-userinfo-service` | [Microsoft Graph User Info Dockerfile](../../../user-identity/reference/microsoft-graph-userinfo-service/Dockerfile) | Component directory | `userinfo.yaml` |
| `event-aggregation-service`, `event-consumer-service` | [Event Aggregation](../../../notifications/reference/event-aggregation-service/BUILDING.md) and [Event Consumer](../../../notifications/reference/event-consumer-service/BUILDING.md) build notes | Each service directory plus `common=notifications/reference/common` | `aggregation.yaml`, `consumer.yaml` |
| `thumbnail-service`, `thumbnail-task-worker` | [Thumbnail Service Dockerfile](../../../thumbnails/reference/thumbnail-service/docker/Dockerfile) | Component directory with targets `server` and `task-worker` | `thumbnails.yaml` (both images) |
| `storage-navigator`, `permission-ui` | [Storage Navigator](../../../examples/navigator-ui/Dockerfile) and [Permission UI](../../../permissions/reference/permission-ui/Dockerfile) Dockerfiles | Separate frontend contexts. Navigator uses its fallback when the optional permission panel is absent. | `navigator.yaml`, `permission-ui.yaml` |
| `live-edit-service` | `service/` in the ovlive checkout, see [Build the companion](live-edit.md#build-the-companion) | `OVLIVE_DIR/service` context | `live-edit.yaml` |

## Move images to a shared cluster

Start a new Bash shell at the same revision on the build host. Follow [Requirements](requirements.md) to set `KUBECONFIG` and `VALUES`. Sign in to the destination registry with `docker login` or your Docker credential helper before the push. This example retags the local `workspace-local` images. Adjust that prefix if you built with a different one. Remove unused targets from `selected` and keep both thumbnail images together. Enter the registry host and project without a scheme or trailing slash.

```bash
# Run in a Bash terminal.
export IMAGES=docs/getting_started/full/images.sh
export IMAGE_PREFIX=workspace-local
selected=(storage-service auto-discovery-service envoy-auth-extension
          microsoft-graph-userinfo-service permission-service event-aggregation-service
          event-consumer-service thumbnail-service thumbnail-task-worker
          storage-navigator permission-ui)
prepare_registry_images() {
  local name destination source target
  [[ -d ${VALUES:-} && ${#selected[@]} -gt 0 ]] || return 1
  TAG=$(git rev-parse --short=12 HEAD) || return 1
  export TAG
  read -r -p 'Destination registry/project: ' destination || return 1
  [[ $destination == */?* && $destination != */ && $destination != *://* ]] || return 1
  bash "$IMAGES" inspect "${selected[@]}" || return 1
  for name in "${selected[@]}"; do
    source="$IMAGE_PREFIX/$name:$TAG"
    target="$destination/$name:$TAG"
    docker tag "$source" "$target" || return 1
  done
  IMAGE_PREFIX="$destination" bash "$IMAGES" inspect "${selected[@]}" || return 1
  IMAGE_PREFIX="$destination" bash "$IMAGES" values "${selected[@]}" || return 1
  export IMAGE_PREFIX="$destination"
  printf 'Ready for review: %s\n' "$IMAGE_PREFIX"
}
prepare_registry_images
```

Stop unless you see `Ready for review` and the intended destination. If the function returns without that line, it stopped at the first failed check:

| Cause | Fix |
| --- | --- |
| `VALUES` is unset or not a directory. | Follow [Prepare the values directory](requirements.md#prepare-the-values-directory), then call `prepare_registry_images` again. |
| The destination has a scheme such as `https://`, a trailing slash, or no project after the host. | Call `prepare_registry_images` again and enter `host/project`, for example `registry.example.com/storage`. |
| `docker image inspect` or `docker tag` reports a missing local tag. | Check the revision and local prefix, rebuild the missing target, then call `prepare_registry_images` again. |

Compare every ID with the source build before uploading. Review the generated files under `$VALUES/images`. Run the following command only for an approved destination, after the image IDs match and you have reviewed the override files.

```bash
# Run in a Bash terminal.
bash "$IMAGES" push "${selected[@]}"
```

Record the registry digest for each image. If the registry returns `denied`, check project access and your Docker credential helper. Keep tokens out of shell history. Proceed to [Storage](storage.md) after the cluster can pull these tags.

| Input | Type | Required | Value and use |
| --- | --- | --- | --- |
| `IMAGE_PREFIX` | String | Yes | Local prefix or registry/project without a scheme or trailing slash |
| `TAG` | String | Yes | Unique Docker tag, normally the abbreviated Git revision |
| `VALUES` | Directory path | For `values` | Private output directory for Helm overrides, outside the clone |
| `OVLIVE_DIR` | Directory path | For Live Edit | Root of the pinned companion checkout |
| `image.repository`, `image.tag` | Strings | For deployment | Full repository name without tag, and the tag loaded or pushed. Thumbnails use `thumbnailService.image.repository` and `thumbnailWorker.image.repository` with one shared tag. |

## Check a private Storage image

For `ImagePullBackOff`, check the pod events, node architecture, registry connectivity, repository, tag and pull permissions. The build host and the cluster can have different registry identities. If using a pull Secret, reference an existing Secret in the workload namespace. `image.pullSecrets` is a list of objects, default `[]`. Each object has one required key, `name` (string), the name of that Secret. The chart writes each name into the pod's `imagePullSecrets`. For example, if the Secret is named `registry-pull`, put this in your private `storage.yaml`.

```yaml
image:
  pullSecrets:
    - name: registry-pull
```

For the initial private install, inspect the [Storage chart](../../../storage/reference/storage-service/helm/templates/storage-service/deployment.yaml) with the image overrides last. If the release already enforces access or publishes events, insert every active [protection and event overlay](notifications.md#connect-storage) before the image file. Keep rendered site data private.

Before you run it, have Helm 3, your private `$VALUES/storage.yaml` and the `$VALUES/images/storage.yaml` that the `values` action wrote in [Move images to a shared cluster](#move-images-to-a-shared-cluster).

```bash
# Run in a Bash terminal at the repository root, in the shell where VALUES is set.
helm template storage-service storage/reference/storage-service/helm \
  -n storage-apis -f "$VALUES/storage.yaml" -f "$VALUES/images/storage.yaml" \
  --skip-tests --show-only templates/storage-service/deployment.yaml
```

Check the image of the `storage-service` container, and of the `storage-service-bootstrap` init container if you configured Postgres metadata (it runs the same image to apply metadata migrations), and the pod's `imagePullSecrets`. A successful render checks the references. If Helm stops with an error, use the symptom table in [Check all charts without deploying](#check-all-charts-without-deploying). Confirm the nodes can pull the image and the workload rolls out before continuing.

## Check all charts without deploying

Use local image names and the example values to check rendering before any push. The following block generates image overrides for all workspace images and [Live Edit](live-edit.md#build-the-companion). Run the commands below in the original build shell with `OVLIVE_DIR` and `LIVE_TAG` from the [companion build](live-edit.md#build-the-companion). The block always works on a fresh private copy of the example values outside the checkout, so it does not read your site values. To check your own values, run the shared-installation check at the end of this section.

```bash
# Run in a Bash terminal.
(
  set -eu
  umask 077
  export VALUES=$(mktemp -d "$HOME/render-test.XXXXXXXX")
  cp docs/getting_started/full/values/*.yaml "$VALUES/"
  bash "$IMAGES" values "${core[@]}" "${extra[@]}"
  TAG="$LIVE_TAG" bash "$IMAGES" values live-edit-service
  bash docs/getting_started/full/check-charts.sh
)
```

The [chart checker](check-charts.sh) lints and renders eleven releases, including both thumbnail images. Expect zero failed charts and your image names for all twelve targets. The checker prints its private render directory. It does not contact Kubernetes.

| Symptom | Cause | Fix |
| --- | --- | --- |
| `VALUES: Set VALUES to your private site values directory`, `OVLIVE_DIR: Set OVLIVE_DIR to the ovlive clone` or `OVLIVE_DIR: Set OVLIVE_DIR to your ovlive checkout` | The variable is not exported in this shell. The first `OVLIVE_DIR` message comes from the image helper, the second from the chart checker. | Export it as in [Build the companion](live-edit.md#build-the-companion) or [Prepare the values directory](requirements.md#prepare-the-values-directory). |
| `LIVE_TAG: unbound variable` | `LIVE_TAG` from the [companion build](live-edit.md#build-the-companion) is not set in this shell. | Set it as in that section and rerun the block. |
| `Error: open` followed by a path under `$VALUES` or `$VALUES/images`, then `: no such file or directory` | A site values file or generated image file is missing. | Compare `$VALUES` with the files in [Choose your overrides](requirements.md#choose-your-overrides) and the override files in the build input table. |
| `[ERROR] templates/: template:` followed by a template path and `can't evaluate field` (from `helm lint`), or `Error: template:` with the same text (from `helm template`) | A value has a different type from the chart's default, for example `image: 5` where the chart expects a map. Most charts ignore keys they do not use, so a misspelled key renders without an error. | Compare the key and its type with the chart's `values.yaml` at your revision. |
| `[ERROR] values.yaml: - config.features: Additional property` followed by a key and `is not allowed` | The Storage Navigator chart's `values.schema.json` accepts only known keys under `config.features`. | Correct the key against that schema at your revision. |

For a shared installation, run `bash docs/getting_started/full/check-charts.sh` again with your populated `VALUES` directory. It reads every site file listed in [Choose your overrides](requirements.md#choose-your-overrides) except `usd-search.yaml`, plus the generated files under `images/`. Compare rendered image tags, Secret references, hostnames and policy scope with your deployment plan. Resolve all sample domains, account numbers and IDs before installing.

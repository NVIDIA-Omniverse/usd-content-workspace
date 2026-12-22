#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# Run from a disposable copy of the source. No push or deployment by default.
set -euo pipefail
: "${IMAGE_PREFIX:?Set IMAGE_PREFIX to a repository prefix without a trailing slash}"
: "${TAG:?Set TAG to your source revision}"
[[ -f storage/reference/storage-service/Dockerfile ]] || { echo "Run from the workspace root" >&2; exit 2; }
[[ $# -gt 1 ]] || { echo "Usage: bash images.sh build|push|load|inspect|values IMAGE..." >&2; exit 2; }
action=$1
shift
for name in "$@"; do
  context=.
  options=()
  case "$name" in
    storage-service)
      component=storage/reference/storage-service
      options=(-f "$component/Dockerfile" --build-arg "COMPONENT_DIR=$component")
      if [[ $action == build ]]; then
        (cd "$component" && cargo metadata --format-version 1 >/dev/null)
      fi ;;
    auto-discovery-service) context=discovery/reference/discovery-service/operator ;;
    microsoft-graph-userinfo-service) context=user-identity/reference/$name ;;
    permission-service) context=permissions/reference/$name; options=(-f "$context/docker/Dockerfile") ;;
    envoy-auth-extension) context=permissions/reference/$name; options=(-f "$context/docker/$name.Dockerfile") ;;
    event-aggregation-service|event-consumer-service)
      context=notifications/reference/$name
      options=(--build-context common=notifications/reference/common) ;;
    thumbnail-service|thumbnail-task-worker)
      context=thumbnails/reference/thumbnail-service
      target=server
      if [[ $name == thumbnail-task-worker ]]; then target=task-worker; fi
      options=(-f "$context/docker/Dockerfile" --target "$target") ;;
    storage-navigator) context=examples/navigator-ui; options=(--build-arg "APP_VERSION=$TAG") ;;
    permission-ui) context=permissions/reference/$name ;;
    live-edit-service) context="${OVLIVE_DIR:?Set OVLIVE_DIR to the ovlive clone}/service" ;;
    *) echo "Unknown image: $name" >&2; exit 2 ;;
  esac
  image="$IMAGE_PREFIX/$name:$TAG"
  printf '%s %s\n' "$action" "$image"
  case "$action" in
    build) docker buildx build --load "${options[@]}" -t "$image" "$context" ;;
    push) docker push "$image" ;;
    load) kind load docker-image "$image" --name ucw-lab ;;
    values)
      : "${VALUES:?Set VALUES to a private directory outside the clone}"
      mkdir -p "$VALUES/images"
      case "$name" in
        auto-discovery-service) file=discovery ;;
        microsoft-graph-userinfo-service) file=userinfo ;;
        envoy-auth-extension) file=auth ;;
        storage-service) file=storage ;;
        permission-service) file=permissions ;;
        event-aggregation-service) file=aggregation ;;
        event-consumer-service) file=consumer ;;
        storage-navigator) file=navigator ;;
        permission-ui) file=permission-ui ;;
        thumbnail-service|thumbnail-task-worker) file=thumbnails ;;
        live-edit-service) file=live-edit ;;
      esac
      {
        echo 'image:'
        printf '  tag: "%s"\n' "$TAG"
        if [[ $file == thumbnails ]]; then
          printf 'thumbnailService:\n  image:\n    repository: "%s/thumbnail-service"\n' "$IMAGE_PREFIX"
          printf 'thumbnailWorker:\n  image:\n    repository: "%s/thumbnail-task-worker"\n' "$IMAGE_PREFIX"
        else
          printf '  repository: "%s/%s"\n' "$IMAGE_PREFIX" "$name"
        fi
      } > "$VALUES/images/$file.yaml" ;;
    inspect) docker image inspect --format '{{.Id}} {{.Architecture}}' "$image" ;;
    *) echo "Unknown action: $action" >&2; exit 2 ;;
  esac
done

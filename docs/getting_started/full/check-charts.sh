# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Render only. No cluster connection or installation.
set -euo pipefail
: "${VALUES:?Set VALUES to your private site values directory}"
: "${OVLIVE_DIR:?Set OVLIVE_DIR to your ovlive checkout}"
umask 077
output=$(mktemp -d "$VALUES/render.XXXXXXXX")
echo "Private render directory: $output"
render() {
  local release=$1 chart=$2 name=$3
  shift 3
  local args=(-n storage-apis -f "$VALUES/$name.yaml" "$@" -f "$VALUES/images/$name.yaml")
  helm lint "$chart" "${args[@]}"
  helm template "$release" "$chart" "${args[@]}" --skip-tests > "$output/$name.yaml"
  grep -E '^[[:space:]]+image: ' "$output/$name.yaml" | sort -u
}
render storage-service storage/reference/storage-service/helm storage \
  -f "$VALUES/storage-auth.yaml" -f "$VALUES/storage-events.yaml"
render auto-discovery-service discovery/reference/discovery-service/operator/helm/auto-discovery-service \
  discovery -f "$VALUES/discovery-auth.yaml"
render envoy-auth-extension permissions/reference/envoy-auth-extension/helm auth
render userinfo-service user-identity/reference/microsoft-graph-userinfo-service/helm/microsoft-graph-userinfo-service \
  userinfo --set httpProxy.enabled=true
render permission-service permissions/reference/permission-service/helm/permission-service \
  permissions -f "$VALUES/permissions-route.yaml"
render event-aggregation-service notifications/reference/event-aggregation-service/helm/event-aggregation-service aggregation
render event-consumer-service notifications/reference/event-consumer-service/helm/event-consumer-service consumer
render thumbnail-service thumbnails/reference/thumbnail-service/helm/thumbnail-service thumbnails \
  --set notifications.eventConsumer.storageEventQueue.enabled=true
render storage-navigator examples/navigator-ui/helm/storage-navigator navigator
render permission-ui permissions/reference/permission-ui/helm/permission-ui permission-ui
render live-edit-service "$OVLIVE_DIR/service/helm/live-edit-service" live-edit

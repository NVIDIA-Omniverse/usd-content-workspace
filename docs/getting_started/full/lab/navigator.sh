#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Install the read-only browser lab from the workspace root in a new namespace.
set -euo pipefail
: "${IMAGE_PREFIX:?Set the local image prefix}" "${TAG:?Set the workspace revision}"
: "${LAB:?Use the disposable lab directory}"
[[ ${KUBECONFIG:-} == "$LAB/config" && $(kubectl config current-context) == kind-ucw-lab ]] ||
  { echo 'Expected the dedicated kind-ucw-lab kubeconfig' >&2; exit 1; }
dir=docs/getting_started/full/lab
images=(storage-service auto-discovery-service storage-navigator)
bash "$dir/../images.sh" inspect "${images[@]}"
bash "$dir/../images.sh" load "${images[@]}"
k=(kubectl --context kind-ucw-lab -n ucw-browser)
"${k[@]}" create namespace ucw-browser
install_chart() {
  local name=$1 chart=$2
  shift 2
  helm install "$name" "$chart" --kube-context kind-ucw-lab -n ucw-browser \
    --set-string image.repository="$IMAGE_PREFIX/$name",image.tag="$TAG" \
    --set image.pullPolicy=Never --wait --timeout 3m "$@"
}
install_chart storage-service storage/reference/storage-service/helm -f "$dir/public-s3.yaml"
# Only advertise the normal Service. The headless Service is for gRPC.
"${k[@]}" annotate service storage-service \
  discovery.omniverse.nvidia.com/enabled=true \
  discovery.omniverse.nvidia.com/visibility=both \
  discovery.omniverse.nvidia.com/external-rest-endpoint=http://127.0.0.1:29361
install_chart auto-discovery-service \
  discovery/reference/discovery-service/operator/helm/auto-discovery-service \
  --set-json 'image.pullSecrets=[]'
"${k[@]}" create configmap lab-navigator-proxy --from-file=nginx.conf="$dir/navigator-nginx.conf"
install_chart storage-navigator examples/navigator-ui/helm/storage-navigator -f "$dir/navigator.yaml"
"${k[@]}" get pods
"${k[@]}" port-forward --address 127.0.0.1 service/storage-navigator 29361:8080

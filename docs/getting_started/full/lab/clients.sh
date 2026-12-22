# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Serve the two browser applications inside the lab, with no ingress.
set -euo pipefail
. docs/getting_started/full/lab/forwards.sh
: "${IMAGE_PREFIX:?Set the local image prefix}" "${TAG:?Set the workspace revision}"
dir=docs/getting_started/full
bash "$dir/images.sh" load storage-navigator permission-ui
check_ui() {
  local name=$1 chart=$2 config=$3 title=$4 http script
  helm install "$name" "$chart" --kube-context kind-ucw-lab -n ucw-lab \
    -f "$dir/values/$config.yaml" --set httpProxy.enabled=false \
    --set-string image.repository="$IMAGE_PREFIX/$name",image.tag="$TAG" \
    --set image.pullPolicy=Never --wait --timeout 3m
  forward "$name" "$name" :8080
  http=$(port "$name" 8080)
  curl -q -fsS --max-time 20 "http://127.0.0.1:$http/" -o "$work/page"
  grep -Fq "<title>$title</title>" "$work/page"
  script=$(sed -n 's/.*src="\(\/assets\/index-[a-zA-Z0-9_-]*\.js\)".*/\1/p' "$work/page")
  [[ $script == /assets/index-*.js ]] || { echo "Missing $name entry script" >&2; exit 1; }
  curl -q -fsS --max-time 20 "http://127.0.0.1:$http$script" -o "$work/bundle" \
    -w '%{content_type}' | grep -qi javascript
  [[ -s "$work/bundle" ]]
  echo "PASS $name: $title and $script"
}
check_ui storage-navigator examples/navigator-ui/helm/storage-navigator navigator 'Storage Navigator'
check_ui permission-ui permissions/reference/permission-ui/helm/permission-ui permission-ui 'Permission Admin Panel'

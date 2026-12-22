# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Install the source-built companion in the disposable lab only.
set -euo pipefail
: "${KUBECONFIG:?Set the dedicated lab kubeconfig}"
: "${OVLIVE_DIR:?Set the ovlive clone path}"
: "${LIVE_TAG:?Set the ovlive image tag}"
: "${IMAGE_PREFIX:?Set the local image prefix}"
[[ $(kubectl config current-context) == kind-ucw-lab ]] || { echo 'Expected kind-ucw-lab' >&2; exit 1; }
k=(kubectl --context kind-ucw-lab -n ucw-lab)
"${k[@]}" rollout status deployment/storage-service --timeout=60s
dir=docs/getting_started/full
TAG="$LIVE_TAG" bash "$dir/images.sh" load live-edit-service
python3 "$dir/lab/live.py"
helm upgrade --install live-edit-service "$OVLIVE_DIR/service/helm/live-edit-service" \
  -n ucw-lab --kube-context kind-ucw-lab -f "$dir/values/live-edit.yaml" \
  --set httpProxy.enabled=false --set authorization.storageServiceEndpoint=http://storage-service:8012 \
  --set-string image.repository="$IMAGE_PREFIX/live-edit-service",image.tag="$LIVE_TAG" \
  --set image.pullPolicy=Never --set replicaCount=1 --set autoscaling.enabled=false \
  --set podDisruptionBudget.enabled=false --wait
log=$(mktemp)
"${k[@]}" port-forward --address 127.0.0.1 svc/live-edit-service :50001 > "$log" 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true; rm -f "$log"' EXIT
for _ in {1..30}; do
  addr=$(awk '/^Forwarding from/ {print $3; exit}' "$log")
  if [[ -n "$addr" ]]; then break; fi
  sleep 1
done
[[ -n "$addr" ]] || { cat "$log" >&2; exit 1; }
service=nvidia.omniverse.live.v1alpha.LiveService
grpcurl -plaintext -max-time 10 "$addr" list | grep -Fx "$service"
if reply=$(grpcurl -plaintext -max-time 10 -d '{}' "$addr" "$service/ListSessions" 2>&1); then
  echo 'Anonymous ListSessions unexpectedly succeeded' >&2
  exit 1
fi
grep -F 'Code: Unauthenticated' <<< "$reply"
echo 'PASS Live Edit v1alpha: anonymous ListSessions rejected'

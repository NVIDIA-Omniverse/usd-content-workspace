# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# One-time installation on the disposable kind cluster. No public routes.
set -euo pipefail
: "${KUBECONFIG:?Set the dedicated lab kubeconfig}"
: "${IMAGE_PREFIX:?Set the local image prefix}"
: "${TAG:?Set the workspace revision}"
[[ $(kubectl config current-context) == kind-ucw-lab ]] || { echo 'Expected kind-ucw-lab' >&2; exit 1; }
dir=docs/getting_started/full
k=(kubectl --context kind-ucw-lab -n ucw-lab)
"${k[@]}" rollout status deployment/storage-service --timeout=60s
bash "$dir/images.sh" load event-aggregation-service event-consumer-service thumbnail-service thumbnail-task-worker
python3 "$dir/lab/queue.py"
args=(--kube-context kind-ucw-lab -n ucw-lab --wait --timeout 4m)
for name in event-aggregation-service event-consumer-service; do
  helm install "$name" "notifications/reference/$name/helm/$name" "${args[@]}" \
    --set-string image.repository="$IMAGE_PREFIX/$name",image.tag="$TAG" \
    --set image.pullPolicy=Never --set envSecretName=lab-events \
    --set principalSource=disabled --set permissions.enabled=false \
    --set policyHook.enabled=false --set channelPoolAutoscaling.enabled=false
done
helm install thumbnail-service thumbnails/reference/thumbnail-service/helm/thumbnail-service "${args[@]}" \
  -f "$dir/lab/thumbnails.yaml" --set-string image.tag="$TAG" \
  --set-string thumbnailService.image.repository="$IMAGE_PREFIX/thumbnail-service" \
  --set-string thumbnailWorker.image.repository="$IMAGE_PREFIX/thumbnail-task-worker"
"${k[@]}" rollout status deployment/thumbnail-service-thumbnail-task-worker --timeout=2m

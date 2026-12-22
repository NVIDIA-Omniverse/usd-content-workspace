# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Check only the local reader's seeded records, never query a real tenant.
set -euo pipefail
. docs/getting_started/full/lab/forwards.sh
: "${IMAGE_PREFIX:?Set the local image prefix}"
: "${TAG:?Set the workspace revision}"
k=(kubectl --context kind-ucw-lab -n ucw-lab)
"${k[@]}" rollout status deployment/storage-service --timeout=60s
dir=docs/getting_started/full
if [[ $# == 0 ]]; then
  bash "$dir/images.sh" load microsoft-graph-userinfo-service
  "${k[@]}" exec deploy/lab-store -- createdb -U postgres lab_directory
  python3 -c 'import secrets; print(secrets.token_hex(16), end="")' |
    "${k[@]}" create secret generic lab-directory --from-file=client-secret=/dev/stdin
  helm install userinfo-service \
    user-identity/reference/microsoft-graph-userinfo-service/helm/microsoft-graph-userinfo-service \
    --kube-context kind-ucw-lab -n ucw-lab -f "$dir/lab/userinfo.yaml" \
    --set-string image.repository="$IMAGE_PREFIX/microsoft-graph-userinfo-service",image.tag="$TAG" --wait
elif [[ $# != 1 || $1 != --conformance ]]; then
  echo "Expected no argument for setup or --conformance for a running lab reader" >&2
  exit 2
fi
"${k[@]}" rollout status deployment/userinfo-service-reader --timeout=60s
forward directory userinfo-service :8080 :50051
http=$(port directory 8080)
base="http://127.0.0.1:$http"
curl -fsS "$base/readyz"
curl -fsS "$base/api/v1beta/users/lab-user" | jq -e '.id == "lab-user"'
curl -fsS "$base/api/v1beta/groups/lab-group" | jq -e '.id == "lab-group"'
echo 'PASS User Info v1beta: static user and group'
if [[ ${1:-} == --conformance ]]; then
  grpc=$(port directory 50051)
  cd user-identity/reference/microsoft-graph-userinfo-service
  cargo run --locked -p userinfo-conformance-test -- \
    --rest-url "$base" --grpc-url "http://127.0.0.1:$grpc"
fi

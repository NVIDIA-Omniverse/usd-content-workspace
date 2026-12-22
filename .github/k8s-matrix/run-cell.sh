#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# One cell of the Kubernetes platform matrix (.github/workflows/k8s-matrix.yml):
# create a kind cluster on NODE_IMAGE, install storage-service and
# auto-discovery-service with rustfs + PostgreSQL behind them, run the chart's
# smoke suite under `helm test`, then the end-to-end checks in verify.sh.
# Writes evidence (versions, image digests, step results, logs) to OUT.
#
# Inputs (environment):
#   CELL              min | max (label only)
#   NODE_IMAGE        kindest/node image, pinned by digest
#   STORAGE_IMAGE     storage-service image ref, already in the local docker
#   DISCOVERY_IMAGE   auto-discovery-service image ref, already local
#   SMOKE_IMAGE       smoke-test base image ref, already local
#   STORAGE_CHART     chart directory or .tgz for storage-service
#   DISCOVERY_CHART   chart directory or .tgz for auto-discovery-service
#   SOURCE            free text recorded in the evidence (build or registry)
#   OUT               evidence directory (created)
#
# Run from the repository root. Exit code is non-zero if any check failed.
# shellcheck disable=SC2329 # the step functions are invoked through step().
set -uo pipefail

: "${CELL:?}" "${NODE_IMAGE:?}" "${STORAGE_IMAGE:?}" "${DISCOVERY_IMAGE:?}" "${SMOKE_IMAGE:?}"
: "${STORAGE_CHART:?}" "${DISCOVERY_CHART:?}" "${OUT:?}"
SOURCE=${SOURCE:-unknown}
NS=k8s-matrix
CLUSTER=k8s-matrix-$CELL
CONTEXT=kind-$CLUSTER
DIR=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$OUT/logs"
KUBECONFIG="$(mktemp -d)/kubeconfig"
export KUBECONFIG
results="$OUT/steps.tsv"
: > "$results"
failed=0

# step NAME COMMAND...: run, log to logs/NAME.log, record pass/fail and seconds.
step() {
  local name=$1 start rc
  shift
  start=$(date +%s)
  echo "::group::$name"
  "$@" 2>&1 | tee "$OUT/logs/$name.log"
  rc=${PIPESTATUS[0]}
  echo "::endgroup::"
  printf '%s\t%s\t%s\n' "$name" "$([[ $rc == 0 ]] && echo pass || echo fail)" "$(( $(date +%s) - start ))" >> "$results"
  if [[ $rc != 0 ]]; then
    echo "::error title=$CELL: $name::failed (exit $rc), see logs/$name.log in the evidence artifact"
    failed=1
  fi
  return "$rc"
}

k() { kubectl --context "$CONTEXT" -n "$NS" "$@"; }

create_cluster() {
  kind create cluster --name "$CLUSTER" --image "$NODE_IMAGE" --wait 180s
  kubectl --context "$CONTEXT" get nodes -o wide
}

load_images() {
  local image
  for image in "$STORAGE_IMAGE" "$DISCOVERY_IMAGE" "$SMOKE_IMAGE"; do
    kind load docker-image "$image" --name "$CLUSTER" || return 1
  done
}

start_backends() {
  kubectl --context "$CONTEXT" create namespace "$NS" || return 1
  # Fresh random credentials per run, sent on stdin and never logged.
  python3 - <<'PY' | k create -f - > /dev/null || return 1
import json, secrets
print(json.dumps({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "matrix-backend"},
                  "stringData": {"S3_ACCESS_KEY_ID": secrets.token_hex(10),
                                 "S3_SECRET_ACCESS_KEY": secrets.token_hex(24),
                                 "DB_PASSWORD": secrets.token_hex(24)}}))
PY
  k apply -f "$DIR/backends.yaml" &&
    k rollout status deployment/postgres --timeout=5m &&
    k rollout status deployment/rustfs --timeout=5m &&
    k wait --for=condition=complete job/create-bucket --timeout=5m &&
    k logs job/create-bucket
}

image_values() {
  # repository:tag split of an image ref, as --set-string arguments.
  local prefix=$1 ref=$2
  echo "--set-string=$prefix.repository=${ref%:*},$prefix.tag=${ref##*:}"
}

install_discovery() {
  helm upgrade --install auto-discovery-service "$DISCOVERY_CHART" \
    --kube-context "$CONTEXT" -n "$NS" \
    "$(image_values image "$DISCOVERY_IMAGE")" \
    --set image.pullPolicy=Never --set-json 'image.pullSecrets=[]' \
    --wait --timeout 5m
}

# The chart's smoke Job is a post-install hook, so a green install already
# means the suite passed once. helm test runs it again for the record.
install_storage() {
  helm upgrade --install storage-service "$STORAGE_CHART" \
    --kube-context "$CONTEXT" -n "$NS" -f "$DIR/storage-values.yaml" \
    "$(image_values image "$STORAGE_IMAGE")" \
    "$(image_values smokeTest.image "$SMOKE_IMAGE")" \
    --wait --timeout 10m
}

helm_test() {
  helm test storage-service --kube-context "$CONTEXT" -n "$NS" --logs --timeout 10m
}

verify() {
  NS=$NS CONTEXT=$CONTEXT bash "$DIR/verify.sh"
}

# Always runs: what was tested, and where.
collect() {
  local f
  kind version > "$OUT/kind-version.txt" 2>&1
  kubectl --context "$CONTEXT" version -o json > "$OUT/kubectl-version.json" 2> /dev/null
  kubectl --context "$CONTEXT" get nodes -o json > "$OUT/nodes.json" 2> /dev/null
  helm list --kube-context "$CONTEXT" -n "$NS" -o json > "$OUT/helm-releases.json" 2> /dev/null
  k get pods -o json > "$OUT/pods.json" 2> /dev/null
  k get pods,jobs,svc -o wide > "$OUT/logs/resources.txt" 2>&1
  k get events --sort-by=.lastTimestamp > "$OUT/logs/events.txt" 2>&1
  for f in deployment/storage-service deployment/auto-discovery-service deployment/rustfs deployment/postgres; do
    k logs "$f" --all-containers --tail=2000 > "$OUT/logs/pod-${f#*/}.txt" 2>&1
  done
  k logs job/storage-service-test-smoke > "$OUT/logs/pod-smoke-test.txt" 2>&1
  for f in "$STORAGE_IMAGE" "$DISCOVERY_IMAGE" "$SMOKE_IMAGE"; do
    docker image inspect --format '{{json .}}' "$f" 2> /dev/null
  done | jq -s '[.[] | {ref: .RepoTags[0], id: .Id, repo_digests: .RepoDigests, arch: .Architecture, created: .Created}]' \
    > "$OUT/images.json"
  python3 "$DIR/evidence.py" --out "$OUT" --cell "$CELL" --node-image "$NODE_IMAGE" \
    --source "$SOURCE" --smoke-log "$OUT/logs/pod-smoke-test.txt"
}

step create-cluster create_cluster &&
  step load-images load_images &&
  step backends start_backends &&
  step install-discovery install_discovery &&
  step install-storage install_storage
step helm-test helm_test
step verify verify
collect
exit $failed

#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# End-to-end checks for a k8s-matrix cell, after the chart smoke suite:
#   1. Auto Discovery publishes storage-service (discovery conformance suite).
#   2. A USD file written over REST v1beta reads back byte for byte.
#   3. Metadata v1beta over gRPC: UpdateMetadataBatch then GetMetadataBatch.
# Adapted from docs/getting_started/full/lab/verify.sh, which targets the
# developer-guide lab namespace instead of this one.
set -euo pipefail
: "${NS:?}" "${CONTEXT:?}"
work=$(mktemp -d)
pids=()
cleanup() {
  for pid in "${pids[@]}"; do kill "$pid" 2> /dev/null || true; done
  for pid in "${pids[@]}"; do wait "$pid" 2> /dev/null || true; done
}
trap cleanup EXIT

forward() {
  local log=$1 name=$2
  shift 2
  kubectl --context "$CONTEXT" -n "$NS" port-forward --address 127.0.0.1 \
    "service/$name" "$@" > "$work/$log" 2>&1 &
  pids+=("$!")
}
port() {
  local result
  for _ in {1..30}; do
    result=$(sed -n "s/^Forwarding from 127\\.0\\.0\\.1:\\([0-9]*\\) -> $2$/\\1/p" "$work/$1")
    if [[ -n "$result" ]]; then echo "$result"; return; fi
    sleep 1
  done
  cat "$work/$1" >&2
  return 1
}

forward discovery auto-discovery-service :8080
forward storage storage-service :8012 :8011
discovery=$(port discovery 8080)
http=$(port storage 8012)
grpc=$(port storage 8011)

catalog="http://127.0.0.1:$discovery/api/v2beta/services"
has_storage='."schema-version" == 2 and any(.services[]; .name == "storage-service" and any(.rest.endpoints[]?; .name == "fileobject"))'
for _ in {1..30}; do
  if curl -fsS --max-time 5 "$catalog" -o "$work/catalog" && jq -e "$has_storage" "$work/catalog" > /dev/null; then break; fi
  sleep 2
done
jq -e "$has_storage" "$work/catalog" > /dev/null || { echo "Missing Storage fileobject endpoint" >&2; cat "$work/catalog" >&2; exit 1; }
uv run --project discovery/reference/discovery-service/operator/conformance --locked \
  discovery-conformance --catalog-url "$catalog" --expect-service storage-service
echo "PASS Discovery v2beta: storage-service listed"

resource="http://rustfs.$NS.svc.cluster.local:9000/scenes/verify/$(date -u +%Y%m%dT%H%M%SZ)-$RANDOM.usda"
encoded=$(jq -rn --arg address "$resource" '$address|@uri')
url="http://127.0.0.1:$http/v1beta/fileobject/by-address/$encoded"
printf '#usda 1.0\n\ndef Cube "Demo" {}\n' > "$work/source"
size=$(wc -c < "$work/source" | tr -d ' ')
curl -fsS --max-time 30 -X PUT "$url?data_object_size=$size&upload_preference=body&fail_if_exists=true" \
  -H 'Content-Type: application/octet-stream' --data-binary @"$work/source" -o /dev/null
curl -fsS --max-time 30 "$url" -o "$work/copy"
cmp "$work/source" "$work/copy"
echo "PASS Storage v1beta: $resource"

metadata() {
  grpcurl -plaintext -max-time 30 -import-path metadata/api/proto \
    -proto nvidia/omniverse/metadata/v1beta/metadata.proto -d "$2" \
    "127.0.0.1:$grpc" "nvidia.omniverse.metadata.v1beta.MetadataService/$1"
}
request=$(jq -cn --arg addr "$resource" '{requests:[{resourceLocation:{resourceAddress:$addr},userMetadataKey:"review"}]}')
metadata UpdateMetadataBatch "$(jq -c '.requests[0].userMetadata="ready"' <<< "$request")" > "$work/update"
jq -e '.results[0].success != null' "$work/update" > /dev/null || { cat "$work/update" >&2; exit 1; }
metadata GetMetadataBatch "$request" > "$work/get"
jq -e '.results[0].success.value == "ready"' "$work/get" > /dev/null || { cat "$work/get" >&2; exit 1; }
echo 'PASS Metadata v1beta: review=ready'

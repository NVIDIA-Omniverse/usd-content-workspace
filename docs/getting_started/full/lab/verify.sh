# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Run from the workspace root. Only write to a new object in the local lab.
set -euo pipefail
. docs/getting_started/full/lab/forwards.sh
forward discovery auto-discovery-service :8080
forward storage storage-service :8012 :8011
discovery=$(port discovery 8080)
http=$(port storage 8012)
grpc=$(port storage 8011)
catalog="http://127.0.0.1:$discovery/api/v2beta/services"
for _ in {1..30}; do
  if curl -fsS --max-time 5 "$catalog" -o "$work/catalog" &&
    jq -e '."schema-version" == 2 and any(.services[]; .name == "storage-service" and any(.rest.endpoints[]?; .name == "fileobject"))' "$work/catalog" >/dev/null; then break; fi
  sleep 2
done
jq -e '."schema-version" == 2 and any(.services[]; .name == "storage-service" and any(.rest.endpoints[]?; .name == "fileobject"))' "$work/catalog" >/dev/null || { echo "Missing Storage fileobject endpoint" >&2; exit 1; }
uv run --project discovery/reference/discovery-service/operator/conformance --locked \
  discovery-conformance --catalog-url "$catalog" --expect-service storage-service
resource="http://lab-mock.ucw-lab.svc.cluster.local/scenes/$(basename "$work").usda"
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
jq -e '.results[0].success != null' "$work/update" || { cat "$work/update" >&2; exit 1; }
metadata GetMetadataBatch "$request" > "$work/get"
jq -e '.results[0].success.value == "ready"' "$work/get" || { cat "$work/get" >&2; exit 1; }
echo 'PASS Metadata v1beta: review=ready'

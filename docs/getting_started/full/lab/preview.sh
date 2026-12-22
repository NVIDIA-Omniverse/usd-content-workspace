# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Use a disposable source, then read the worker output through Storage.
set -euo pipefail
. docs/getting_started/full/lab/forwards.sh
forward storage storage-service :8012
forward thumbnail thumbnail-service :3000 :50051
http=$(port storage 8012)
rest=$(port thumbnail 3000)
grpc=$(port thumbnail 50051)
base="http://127.0.0.1:$http/v1beta/fileobject/by-address"
# The service requires a bearer header even with unauthenticated lab Storage.
# Use an inert local value, never an actual identity provider credential.
fixture=lab-only
endpoint="http://127.0.0.1:$rest/v1alpha/thumbnails"
root=http://lab-mock.ucw-lab.svc.cluster.local/scenes
address="$root/$(basename "$work").png"
input=examples/navigator-ui/src/assets/logo.png
encoded=$(jq -rn --arg address "$address" '$address|@uri')
size=$(wc -c < "$input" | tr -d ' ')
curl -fsS --max-time 60 -X PUT "$base/$encoded?data_object_size=$size&upload_preference=body&fail_if_exists=true" \
  -H 'Content-Type: application/octet-stream' --data-binary @"$input" -o /dev/null
echo "Uploaded $address"
curl --fail-with-body -sS --max-time 60 -X POST "$endpoint" -H "Authorization: Bearer $fixture" -H 'Content-Type: application/json' \
  -d "$(jq -cn --arg addr "$address" '{resource_address:$addr}')" -o "$work/create" ||
  { cat "$work/create" >&2; exit 1; }
jq -e '(.failed // []) | length == 0' "$work/create" || { cat "$work/create" >&2; exit 1; }
for _ in {1..40}; do
  curl -fsSG --max-time 15 "$endpoint" -H "Authorization: Bearer $fixture" --data-urlencode "association_target_resource_address=$address" -o "$work/result"
  if preview=$(jq -er '.thumbnails[0].thumbnail.resource_address // empty' "$work/result"); then break; fi
  sleep 2
done
[[ $preview == "$root/previews/"* ]] || { echo "No lab preview for $address" >&2; exit 1; }
encoded=$(jq -rn --arg address "$preview" '$address|@uri')
curl -fsS --max-time 60 "$base/$encoded?download_preference=body" -o "$work/preview"
python3 - "$work/preview" <<'PY'
from pathlib import Path
import struct
import sys

data = Path(sys.argv[1]).read_bytes()
if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR" or data[-8:-4] != b"IEND":
    sys.exit("Expected a complete PNG")
width, height = struct.unpack(">II", data[16:24])
if not (0 < width <= 256 and 0 < height <= 256):
    sys.exit("Invalid preview dimensions")
print(f"PASS Thumbnail: {width}x{height} PNG, {len(data)} bytes")
PY
if [[ ${1:-} == --conformance ]]; then
  cd thumbnails/reference/thumbnail-service
  cargo run --locked -p thumbnail-conformance-test -- \
    --bearer-token "$fixture" --rest-url "http://127.0.0.1:$rest" --grpc-url "http://127.0.0.1:$grpc" --source-file "$address"
fi

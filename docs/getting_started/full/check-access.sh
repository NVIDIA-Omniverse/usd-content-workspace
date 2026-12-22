# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Exercise a unique test object on the API endpoint, never on the bucket directly.
set -euo pipefail
umask 077
: "${STORAGE_URL:?Set the HTTPS Storage REST base URL}"
: "${PREFIX:?Set the disposable canonical resource prefix ending in /}"
: "${AUTH_CONFIG:?Set the writer curl file}"
: "${READER_CONFIG:?Set the reader curl file}"
: "${DENIED_CONFIG:?Set the curl file for the ungranted identity}"
[[ $STORAGE_URL == https://* && $PREFIX == https://*/ ]] || { echo 'Expected HTTPS URLs and a trailing slash on PREFIX' >&2; exit 2; }
work=$(mktemp -d)
trap 'rm -f "$work"/{original,copy,denied}; rmdir "$work"' EXIT
address="${PREFIX}guide-$(basename "$work").usda"
encoded=$(jq -rn --arg uri "$address" '$uri|@uri')
url="${STORAGE_URL%/}/v1beta/fileobject/by-address/$encoded"
printf '#usda 1.0\n\ndef Cube "Demo" {}\n' > "$work/original"
request() {
  local config=$1 expected=$2 status
  shift 2
  status=$(curl -q --config "$config" --proto '=https' -sS --max-time 60 -w '%{http_code}' "$@")
  if [[ $status != $expected ]]; then
    echo "Expected $expected, received $status" >&2
    exit 1
  fi
}
read_back() {
  request "$1" 200 -o "$work/copy" "$url?download_preference=body"
  cmp "$work/original" "$work/copy"
}
size=$(wc -c < "$work/original" | tr -d ' ')
request "$AUTH_CONFIG" '2??' -o /dev/null -X PUT -H 'Content-Type: application/octet-stream' \
  --data-binary @"$work/original" "$url?upload_preference=body&data_object_size=$size&fail_if_exists=true"
read_back "$AUTH_CONFIG"
read_back "$READER_CONFIG"
request "$READER_CONFIG" 403 -o "$work/denied" -X PUT -H 'Content-Type: application/octet-stream' \
  --data-binary 'denied' "$url?upload_preference=body&data_object_size=6"
request "$DENIED_CONFIG" 403 -o "$work/denied" "$url?download_preference=body"
if cmp -s "$work/denied" "$work/original"; then echo 'Denied response leaked the object' >&2; exit 1; fi
read_back "$AUTH_CONFIG"
echo "PASS Storage access: $address"

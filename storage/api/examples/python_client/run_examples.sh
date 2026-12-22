#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

#
# Smoke test of the Python client examples in this directory against an already running Storage API service,
# for example the local filesystem service example (`local-filesystem-service filesystem --static-dir <dir>`).
#
# Every example runs end to end over REST and gRPC in a new, uniquely named folder below the resource base:
# upload (body, redirect, multipart and the service's choice), stat, list, download (body, redirect and the
# service's choice) compared byte for byte with the uploaded file, delete, and a stat that must then fail with
# not found (404 / NOT_FOUND).
# Prints PASS or FAIL per step and a summary, and exits non-zero when any step failed.
#
# Environment:
#   TEST_STORAGE_API_REST_ENDPOINT  REST endpoint of the service (default: http://localhost:8011)
#   TEST_STORAGE_API_GRPC_ENDPOINT  gRPC endpoint of the service (default: localhost:50051)
#   TEST_STORAGE_API_RESOURCE_BASE  writable folder address to test in (default: file-storage://fileservice)
#   PYTHON                          Python interpreter with requirements.txt and the generated stubs installed
#                                   (default: python, else python3)
#   WAIT_FOR_SERVICE_SECONDS        how long to wait for the service to accept connections (default: 30)
#

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -z "${PYTHON:-}" ]; then
  if command -v python >/dev/null 2>&1; then
    PYTHON=python
  else
    PYTHON=python3
  fi
fi

export TEST_STORAGE_API_REST_ENDPOINT="${TEST_STORAGE_API_REST_ENDPOINT:-http://localhost:8011}"
export TEST_STORAGE_API_GRPC_ENDPOINT="${TEST_STORAGE_API_GRPC_ENDPOINT:-localhost:50051}"
RESOURCE_BASE="${TEST_STORAGE_API_RESOURCE_BASE:-file-storage://fileservice}"
RESOURCE_BASE="${RESOURCE_BASE%/}"
WAIT_FOR_SERVICE_SECONDS="${WAIT_FOR_SERVICE_SECONDS:-30}"

RUN_ID="python-client-examples-$(date +%Y%m%d%H%M%S)-$$-${RANDOM}"
FOLDER="$RESOURCE_BASE/$RUN_ID"
WORK_DIR="$(mktemp -d)"
trap 'rm -rf -- "$WORK_DIR"' EXIT

PASSED=0
FAILED=0
FAILED_STEPS=()

# Run one step, recording PASS or FAIL. A failing step prints its output and does not stop the run.
step() {
  local name="$1"
  shift
  local log="$WORK_DIR/step-$((PASSED + FAILED + 1)).log"
  if "$@" >"$log" 2>&1; then
    PASSED=$((PASSED + 1))
    echo "PASS $name"
  else
    FAILED=$((FAILED + 1))
    FAILED_STEPS+=("$name")
    echo "FAIL $name"
    sed 's/^/    /' "$log"
  fi
}

example() {
  "$PYTHON" "$SCRIPT_DIR/$1" "${@:2}"
}

# expect_failure <expected output> <command...>: the command must fail and print the expected text, such as the status.
expect_failure() {
  local expected="$1"
  shift
  local output
  if output="$("$@" 2>&1)"; then
    printf '%s\n' "$output"
    return 1
  fi
  printf '%s\n' "$output"
  grep -Fq -- "$expected" <<<"$output"
}

# The status a failing example prints for a data object that does not exist.
not_found_status() {
  if [ "$1" = rest ]; then
    echo "returned 404"
  else
    echo "NOT_FOUND"
  fi
}

# stat_shows_size <rest|grpc> <address> <size>
stat_shows_size() {
  local output
  output="$(example "$1_simple.py" "$2")" || return 1
  printf '%s\n' "$output"
  local expected
  if [ "$1" = rest ]; then
    expected="'data_object_size': $3"
  else
    expected="$2: size $3"
  fi
  # The quoted part matches literally; the size must not be followed by another digit.
  [[ $output == *"$expected" || $output == *"$expected"[!0-9]* ]]
}

# download_matches <rest|grpc> <address> <body|redirect|default>
download_matches() {
  local output_file="$WORK_DIR/download-$1-$3-${2##*/}"
  local preference=()
  if [ "$3" != default ]; then
    preference=(--download-preference "$3")
  fi
  example "$1_download.py" "$2" "$output_file" ${preference[@]+"${preference[@]}"} || return 1
  cmp "$PAYLOAD" "$output_file"
}

# list_shows <rest|grpc> <list options...> -- <address...>
list_shows() {
  local protocol="$1"
  shift
  local options=()
  while [ "$1" != -- ]; do
    options+=("$1")
    shift
  done
  shift
  local output
  output="$(example "${protocol}_list.py" "$FOLDER" ${options[@]+"${options[@]}"})" || return 1
  printf '%s\n' "$output"
  local address label
  for address in "$@"; do
    # The examples print addresses with Python's repr(), so build the expected label the same way.
    label="$("$PYTHON" -c 'import sys; print(repr(sys.argv[1]))' "$address")" || return 1
    grep -Fq "data object; address=$label" <<<"$output" || return 1
  done
}

check_environment() {
  "$PYTHON" -c "import grpc, requests, nvidia.omniverse.storage.fileobject.v1alpha.fileobject_service_pb2_grpc, nvidia.omniverse.storage.filefolder.v1alpha.filefolder_service_pb2_grpc"
}

wait_for_service() {
  "$PYTHON" - "$WAIT_FOR_SERVICE_SECONDS" <<'EOF'
import os
import sys
import time

import grpc
import requests

deadline = time.monotonic() + float(sys.argv[1])
rest_endpoint = os.environ["TEST_STORAGE_API_REST_ENDPOINT"]
grpc_endpoint = os.environ["TEST_STORAGE_API_GRPC_ENDPOINT"]
while True:
    try:
        requests.get(rest_endpoint, timeout=2)
        break
    except requests.RequestException:
        if time.monotonic() > deadline:
            sys.exit(f"The REST endpoint {rest_endpoint} does not accept connections")
        time.sleep(0.5)
with grpc.insecure_channel(grpc_endpoint) as channel:
    try:
        grpc.channel_ready_future(channel).result(timeout=max(1.0, deadline - time.monotonic()))
    except grpc.FutureTimeoutError:
        sys.exit(f"The gRPC endpoint {grpc_endpoint} does not accept connections")
EOF
}

echo "Python client examples against REST $TEST_STORAGE_API_REST_ENDPOINT and gRPC $TEST_STORAGE_API_GRPC_ENDPOINT"
echo "Test folder: $FOLDER"

if ! check_environment; then
  echo "FAIL $PYTHON cannot import grpc, requests and the generated nvidia.omniverse.storage stubs." >&2
  echo "Install requirements.txt and the local filesystem service example, or put the generated stubs on PYTHONPATH." >&2
  exit 2
fi
if ! wait_for_service; then
  echo "FAIL the service is not running; start it first, e.g. local-filesystem-service filesystem --static-dir <dir>" >&2
  exit 2
fi

# An odd size, so that multipart uploads have a remainder to distribute.
PAYLOAD="$WORK_DIR/payload.bin"
"$PYTHON" -c "import os, sys; open(sys.argv[1], 'wb').write(os.urandom(1024 * 1024 + 123))" "$PAYLOAD"
PAYLOAD_SIZE="$(wc -c <"$PAYLOAD" | tr -d ' ')"

for protocol in rest grpc; do
  addresses=()
  for upload in body redirect multipart default; do
    address="$FOLDER/$protocol-upload-$upload.bin"
    addresses+=("$address")
    preference=()
    if [ "$upload" != default ]; then
      preference=(--upload-preference "$upload")
    fi
    step "$protocol upload ($upload) $address" example "${protocol}_upload.py" "$address" "$PAYLOAD" ${preference[@]+"${preference[@]}"}
    step "$protocol stat $address" stat_shows_size "$protocol" "$address" "$PAYLOAD_SIZE"
    for download in body redirect default; do
      step "$protocol download ($download) $address" download_matches "$protocol" "$address" "$download"
    done
  done

  step "$protocol list $FOLDER" list_shows "$protocol" -- "${addresses[@]}"
  step "$protocol list --stat $FOLDER" list_shows "$protocol" --stat -- "${addresses[@]}"

  for address in "${addresses[@]}"; do
    step "$protocol delete $address" example "${protocol}_delete.py" "$address"
    step "$protocol stat fails after delete $address" expect_failure "$(not_found_status "$protocol")" example "${protocol}_simple.py" "$address"
  done
done

echo
echo "Summary: $PASSED passed, $FAILED failed"
if [ "$FAILED" -ne 0 ]; then
  for name in "${FAILED_STEPS[@]}"; do
    echo "  failed: $name"
  done
  echo "RESULT: FAIL"
  exit 1
fi
echo "RESULT: PASS"

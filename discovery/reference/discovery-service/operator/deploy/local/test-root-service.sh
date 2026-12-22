#!/bin/sh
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

# End-to-end check for httpProxy.rootService: with it enabled, `/` is served by
# a stand-in storage-navigator while /api/* stays with the discovery service.
# Expects ./install.sh to have deployed the base release. The release is
# restored to its original values on exit.

set -eu

CONTEXT=${CONTEXT:-docker-desktop}
NAMESPACE=${NAMESPACE:-discovery-routing-test}
CONTOUR_NAMESPACE=${CONTOUR_NAMESPACE:-projectcontour}
LOCAL_PORT=${LOCAL_PORT:-18081}
HOST=${HOST:-discovery.local}
SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
ROOT_DIR=$(CDPATH='' cd -- "$SCRIPT_DIR/../.." && pwd)
CHART=$ROOT_DIR/helm/auto-discovery-service
PF_LOG=${TMPDIR:-/tmp}/discovery-root-service-port-forward.log
PF_PID=""
MARKER=mock-storage-navigator

for command in kubectl helm curl jq; do
  command -v "$command" >/dev/null 2>&1 || { echo "error: $command is required" >&2; exit 1; }
done

helm_upgrade() {
  helm upgrade discovery-routing "$CHART" \
    --kube-context "$CONTEXT" \
    --namespace "$NAMESPACE" \
    --values "$SCRIPT_DIR/values.yaml" \
    --wait --timeout 3m "$@"
}

# shellcheck disable=SC2329 # Invoked through trap.
cleanup() {
  if [ -n "$PF_PID" ]; then
    kill "$PF_PID" 2>/dev/null || true
    wait "$PF_PID" 2>/dev/null || true
  fi
  helm_upgrade >/dev/null 2>&1 || echo "warning: could not restore discovery-routing release" >&2
  kubectl --context "$CONTEXT" -n "$NAMESPACE" delete -f "$SCRIPT_DIR/mock-navigator.yaml" \
    --ignore-not-found >/dev/null 2>&1 || true
}
trap cleanup EXIT HUP INT TERM

kubectl --context "$CONTEXT" -n "$NAMESPACE" apply -f "$SCRIPT_DIR/mock-navigator.yaml"
kubectl --context "$CONTEXT" -n "$NAMESPACE" rollout status deployment/storage-navigator --timeout=180s

helm_upgrade --set httpProxy.rootService.enabled=true

proxy_name=auto-discovery-service-external
attempt=0
while [ "$attempt" -lt 60 ]; do
  valid=$(kubectl --context "$CONTEXT" -n "$NAMESPACE" get httpproxy "$proxy_name" \
    -o jsonpath='{.status.conditions[?(@.type=="Valid")].status}' 2>/dev/null || true)
  [ "$valid" = "True" ] && break
  attempt=$((attempt + 1))
  sleep 2
done
if [ "${valid:-}" != "True" ]; then
  kubectl --context "$CONTEXT" -n "$NAMESPACE" describe httpproxy "$proxy_name" >&2 || true
  echo "error: HTTPProxy did not become valid" >&2
  exit 1
fi

kubectl --context "$CONTEXT" -n "$CONTOUR_NAMESPACE" port-forward service/envoy "$LOCAL_PORT:80" >"$PF_LOG" 2>&1 &
PF_PID=$!

fetch() {
  curl --silent --show-error -H "Host: $HOST" "http://127.0.0.1:$LOCAL_PORT$1"
}

# Wait for Envoy to pick up the new routes.
attempt=0
while [ "$attempt" -lt 30 ]; do
  if fetch / 2>/dev/null | grep -q "$MARKER"; then
    break
  fi
  if ! kill -0 "$PF_PID" 2>/dev/null; then
    cat "$PF_LOG" >&2
    echo "error: Envoy port-forward exited" >&2
    exit 1
  fi
  attempt=$((attempt + 1))
  sleep 1
done

assert_navigator() {
  body=$(fetch "$1")
  printf '%s' "$body" | grep -q "$MARKER" || {
    echo "error: $1 was not served by the root service" >&2
    printf '%s\n' "$body" >&2
    exit 1
  }
  echo "PASS $1 -> root service"
}

assert_discovery() {
  body=$(fetch "$1")
  printf '%s' "$body" | jq -e "$2" >/dev/null || {
    echo "error: $1 was not served by the discovery service" >&2
    printf '%s\n' "$body" >&2
    exit 1
  }
  echo "PASS $1 -> discovery service"
}

assert_navigator /
assert_navigator /index.html
assert_discovery /api/v2/services '."schema-version" == 2'
assert_discovery /api/v1/services '."schema-version" == 1'
assert_discovery /api/v1/auth-config '.clients.default.client_id == "local-routing-test-client"'
assert_discovery /api/v2/auth-config '.clients.default.client_id == "local-routing-test-client"'

# Disabling rootService must hand `/` back to the discovery service.
helm_upgrade --set httpProxy.rootService.enabled=false >/dev/null
attempt=0
while [ "$attempt" -lt 30 ]; do
  fetch / 2>/dev/null | grep -q "$MARKER" || break
  attempt=$((attempt + 1))
  sleep 1
done
if fetch / | grep -q "$MARKER"; then
  echo "error: / is still served by the root service after disabling it" >&2
  exit 1
fi
echo "PASS / no longer routes to the root service when disabled"

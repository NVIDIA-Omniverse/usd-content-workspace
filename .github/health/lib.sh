# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Shared helpers for the container health checks in this directory.
#
# Each check script sources this file, starts the image under test (and any
# backend it cannot start without) on a private Docker network, and then probes
# the endpoints the component's Helm chart uses for its liveness and readiness
# probes. The image is passed in IMAGE; docker-image.yml and public-build.yml
# build it with load: true and run the script right after the build.
#
# Every container started through run_container is removed on exit, and its
# logs are printed in a collapsed group, so a failed check shows why the
# service did not come up.

set -euo pipefail

: "${IMAGE:?IMAGE must name the image to check}"

# How long a probe keeps retrying before the check fails, in seconds.
HEALTH_TIMEOUT=${HEALTH_TIMEOUT:-120}
# How long a service must stay up after its first healthy answer. A service
# that answers once and then exits (a failed connection retried a few times,
# say) passes a single probe; this catches it.
HEALTH_SETTLE=${HEALTH_SETTLE:-10}

HEALTH_NETWORK=health-check-$$
HEALTH_DIR=$(mktemp -d "${RUNNER_TEMP:-/tmp}/health.XXXXXX")
# Files written here are mounted into containers that run as non-root users
# with other uids than the runner's.
chmod 755 "$HEALTH_DIR"
HEALTH_CONTAINERS=()

docker network create "$HEALTH_NETWORK" >/dev/null

health_cleanup() {
  local status=$?
  local name
  for name in "${HEALTH_CONTAINERS[@]}"; do
    echo "::group::docker logs $name"
    docker logs "$name" 2>&1 | tail -n 300 || true
    echo "::endgroup::"
  done
  if [ "${#HEALTH_CONTAINERS[@]}" -gt 0 ]; then
    docker rm -f "${HEALTH_CONTAINERS[@]}" >/dev/null 2>&1 || true
  fi
  docker network rm "$HEALTH_NETWORK" >/dev/null 2>&1 || true
  exit "$status"
}
trap health_cleanup EXIT

# run_container NAME DOCKER_RUN_ARGS... IMAGE [ARGS...]
# Starts a detached container on the check network, reachable from the other
# containers by NAME.
run_container() {
  local name=$1
  shift
  HEALTH_CONTAINERS+=("$name")
  docker run -d --name "$name" --network "$HEALTH_NETWORK" "$@" >/dev/null
  echo "started $name"
}

# Fails the check if the container is no longer running.
require_running() {
  local name=$1
  if [ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" != "true" ]; then
    echo "::error::$name is not running (exit code $(docker inspect -f '{{.State.ExitCode}}' "$name" 2>/dev/null || echo unknown))"
    return 1
  fi
}

# wait_healthy NAME
# Waits for a container started with --health-cmd to report healthy. Used for
# backend containers such as RabbitMQ.
wait_healthy() {
  local name=$1 deadline=$((SECONDS + HEALTH_TIMEOUT)) state
  while :; do
    state=$(docker inspect -f '{{.State.Health.Status}}' "$name")
    [ "$state" = "healthy" ] && { echo "$name is healthy"; return 0; }
    require_running "$name"
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "::error::$name did not become healthy within ${HEALTH_TIMEOUT}s (state: $state)"
      return 1
    fi
    sleep 2
  done
}

# wait_http CONTAINER URL
# Retries GET URL until it answers 200, failing early if CONTAINER exits.
wait_http() {
  local name=$1 url=$2 deadline=$((SECONDS + HEALTH_TIMEOUT)) code
  while :; do
    code=$(curl -s -o "$HEALTH_DIR/body" -w '%{http_code}' --max-time 5 "$url" || true)
    if [ "$code" = "200" ]; then
      echo "GET $url -> 200: $(head -c 300 "$HEALTH_DIR/body")"
      return 0
    fi
    require_running "$name"
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "::error::GET $url did not answer 200 within ${HEALTH_TIMEOUT}s (last status: ${code:-none})"
      head -c 1000 "$HEALTH_DIR/body" 2>/dev/null || true
      return 1
    fi
    sleep 2
  done
}

# grpc_health_probe is a static binary from the grpc-ecosystem project. It
# carries the grpc.health.v1 descriptors itself, so it also checks services
# that do not enable gRPC reflection.
GRPC_HEALTH_PROBE_VERSION=v0.4.56
GRPC_HEALTH_PROBE_SHA256=dc13e24d92cdd05d1eb9faf7192c65057dc5b52d38b01aa56188e6899604ec93

install_grpc_health_probe() {
  GRPC_HEALTH_PROBE="$HEALTH_DIR/grpc_health_probe"
  [ -x "$GRPC_HEALTH_PROBE" ] && return 0
  curl -fsSL -o "$GRPC_HEALTH_PROBE" \
    "https://github.com/grpc-ecosystem/grpc-health-probe/releases/download/${GRPC_HEALTH_PROBE_VERSION}/grpc_health_probe-linux-amd64"
  echo "${GRPC_HEALTH_PROBE_SHA256}  $GRPC_HEALTH_PROBE" | sha256sum -c --quiet
  chmod +x "$GRPC_HEALTH_PROBE"
}

# wait_grpc CONTAINER ADDR [SERVICE]
# Retries grpc.health.v1.Health/Check against ADDR until it reports SERVING.
# SERVICE defaults to "", the server's overall status.
wait_grpc() {
  local name=$1 addr=$2 service=${3:-} deadline=$((SECONDS + HEALTH_TIMEOUT)) out
  install_grpc_health_probe
  while :; do
    if out=$("$GRPC_HEALTH_PROBE" -addr="$addr" -service="$service" -connect-timeout=5s -rpc-timeout=5s 2>&1); then
      echo "grpc health $addr service=\"$service\": $out"
      return 0
    fi
    require_running "$name"
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "::error::gRPC health check on $addr (service \"$service\") did not report SERVING within ${HEALTH_TIMEOUT}s: $out"
      return 1
    fi
    sleep 2
  done
}

# settle CONTAINER
# Waits HEALTH_SETTLE seconds and checks the container is still running.
settle() {
  sleep "$HEALTH_SETTLE"
  require_running "$1"
  echo "$1 is still running after ${HEALTH_SETTLE}s"
}

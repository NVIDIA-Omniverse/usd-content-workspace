# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Run only in a disposable source checkout. The upstream test fixtures use
# local test identities. Never expose their ports or inject real tokens.
set -euo pipefail
: "${IMAGE_PREFIX:?Set IMAGE_PREFIX and TAG as in the build guide}"
: "${TAG:?Set TAG as in the build guide}"
case "${1:-}" in
  event-aggregation-service|event-consumer-service) name=$1 ;;
  *) echo "Expected event-aggregation-service or event-consumer-service" >&2; exit 2 ;;
esac
cd "notifications/reference/$name"
export SERVICE_IMAGE="$IMAGE_PREFIX/$name:$TAG"
export CONFORMANCE_IMAGE="$IMAGE_PREFIX/$name-tests:$TAG"
unset CONFORMANCE_AUTH_TOKEN CONFORMANCE_AUTH_REQUIRED
docker image inspect "$SERVICE_IMAGE" >/dev/null
docker buildx build --load -f conformance_tests/Dockerfile -t "$CONFORMANCE_IMAGE" .
cd conformance_tests
mkdir -p reports
override=$(mktemp "$PWD/isolated.XXXXXXXX")
printf 'services:\n  %s:\n    ports: !reset []\nnetworks:\n  conformance-net:\n    internal: true\n' "$name" > "$override"
project="ucw-$name-$$"
compose=(docker compose -p "$project" -f docker-compose.yml -f "$override")
cleanup() {
  "${compose[@]}" down --volumes
  rm -f "$override"
}
trap cleanup EXIT
"${compose[@]}" config --format json | jq -e --arg name "$name" \
  '(.services[$name].ports // [] | length) == 0 and .networks["conformance-net"].internal == true'
"${compose[@]}" run --rm conformance-tests

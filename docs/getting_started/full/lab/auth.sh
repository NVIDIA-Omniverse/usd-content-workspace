# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Start only the isolated health check, with no identity provider or proxy.
set -euo pipefail
: "${IMAGE_PREFIX:?Set the local image prefix}" "${TAG:?Set the workspace revision}"
: "${LAB:?Use the private lab directory visible to Docker}"
config=$(mktemp "$LAB/health.XXXXXXXX")
id=
cleanup() {
  if [[ -n $id ]]; then docker stop "$id" >/dev/null || true; fi
  rm -f "$config"
}
trap cleanup EXIT
printf '[auth]\nenabled = false\n' > "$config"
# Container runs as a different user. This file holds only the test switch.
chmod 644 "$config"
id=$(docker run --rm -d -p 127.0.0.1::50051 \
  -v "$config:/app/envoy-ext-config.toml:ro" "$IMAGE_PREFIX/envoy-auth-extension:$TAG")
addr=$(docker port "$id" 50051/tcp)
[[ $addr == 127.0.0.1:* ]]
for _ in {1..20}; do
  if grpcurl -plaintext -max-time 3 -import-path permissions/reference/envoy-auth-extension/tools \
    -proto health.proto -d '{"service":"envoy.service.auth.v3.Authorization"}' \
    "$addr" grpc.health.v1.Health/Check | jq -e '.status == "SERVING"' >/dev/null; then
    echo "PASS Envoy auth extension: SERVING"
    exit 0
  fi
  sleep 1
done
echo "No SERVING response from the local auth extension" >&2
exit 1

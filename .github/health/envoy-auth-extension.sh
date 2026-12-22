#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# envoy-auth-extension: the chart probes gRPC health on port 50051
# (helm/templates/deployment.yaml).
#
# The image reads /app/envoy-ext-config.toml, which it does not ship, so the
# check mounts one. Authentication is off, so the service does not fetch an
# OpenID configuration at startup; every other setting keeps its default.

. "$(dirname "$0")/lib.sh"

cat > "$HEALTH_DIR/envoy-ext-config.toml" <<'TOML'
[auth]
enabled = false
TOML
chmod 644 "$HEALTH_DIR/envoy-ext-config.toml"

run_container envoy-auth-extension \
  -p 127.0.0.1:50051:50051 \
  -v "$HEALTH_DIR/envoy-ext-config.toml:/app/envoy-ext-config.toml:ro" \
  "$IMAGE"

probes() {
  wait_grpc envoy-auth-extension 127.0.0.1:50051
  wait_grpc envoy-auth-extension 127.0.0.1:50051 envoy.service.auth.v3.Authorization
}

probes
settle envoy-auth-extension
probes

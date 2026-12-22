#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# permission-service: the chart probes GET /health on the HTTP port, 3000
# (helm values.yaml). The service runs in its config-file database mode with
# authentication off, as in README.md's "Run with Docker (Config File)", so it
# needs neither Postgres nor an identity provider.

. "$(dirname "$0")/lib.sh"

cat > "$HEALTH_DIR/policies.yaml" <<'YAML'
policies:
  - policy: "permit(principal, action, resource);"
YAML
cat > "$HEALTH_DIR/metadata.yaml" <<'YAML'
services:
  - name: "health-check"
    actions:
      - "read"
    resourceTypes:
      - type: "document"
YAML
chmod 644 "$HEALTH_DIR"/*.yaml

run_container permission-service \
  -p 127.0.0.1:3000:3000 \
  -v "$HEALTH_DIR/policies.yaml:/etc/permission-config/policies.yaml:ro" \
  -v "$HEALTH_DIR/metadata.yaml:/etc/permission-config/metadata.yaml:ro" \
  -e ENABLE_AUTH=false \
  -e DATABASE_TYPE=config-file \
  -e INIT_POLICIES_FILE=/etc/permission-config/policies.yaml \
  -e INIT_METADATA_FILE=/etc/permission-config/metadata.yaml \
  "$IMAGE"

probes() {
  wait_http permission-service http://127.0.0.1:3000/health
}

probes
settle permission-service
probes

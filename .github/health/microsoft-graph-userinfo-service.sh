#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# microsoft-graph-userinfo-service: the chart probes GET /healthz (liveness)
# and GET /readyz (readiness) on the HTTP port, 8080.
#
# With the cache off the service reads users from Microsoft Graph on demand,
# so it needs neither Postgres nor a Graph sync to become ready. The Entra
# credentials are placeholders: the client makes no Graph call until a user is
# requested.

. "$(dirname "$0")/lib.sh"

run_container userinfo \
  -p 127.0.0.1:8080:8080 \
  -e AZURE_TENANT_ID=00000000-0000-0000-0000-000000000000 \
  -e AZURE_CLIENT_ID=00000000-0000-0000-0000-000000000000 \
  -e AZURE_CLIENT_SECRET=health-check \
  -e CACHE_ENABLED=false \
  "$IMAGE"

probes() {
  wait_http userinfo http://127.0.0.1:8080/healthz
  wait_http userinfo http://127.0.0.1:8080/readyz
}

probes
settle userinfo
probes

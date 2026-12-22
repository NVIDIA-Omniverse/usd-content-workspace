#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# auto-discovery-service: the chart probes GET /api/v2beta/services on the
# internal port, 8080; the service has no separate health route.
#
# Off a cluster the service cannot reach the Kubernetes API, so the check runs
# it in static-endpoint mode, which skips Kubernetes discovery. The one static
# endpoint points nowhere; the service still answers with what it has found.

. "$(dirname "$0")/lib.sh"

run_container auto-discovery-service \
  -p 127.0.0.1:8080:8080 \
  -p 127.0.0.1:8081:8081 \
  -e STATIC_ENDPOINTS=health-check=http://127.0.0.1:1 \
  "$IMAGE"

probes() {
  wait_http auto-discovery-service http://127.0.0.1:8080/api/v2beta/services
}

probes
settle auto-discovery-service
probes

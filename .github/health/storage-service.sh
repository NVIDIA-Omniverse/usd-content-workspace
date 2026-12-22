#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# storage-service: the chart probes gRPC health on the probe service, port
# 8100 (helm/templates/storage-service/deployment.yaml). The service has no
# HTTP health route. The probe service is off by default, and the service
# refuses to start without some configuration, so the check passes a minimal
# inline config that turns it on; every other section keeps its default,
# which leaves permissions, Redis and the caches off and configures no
# storage backend.

. "$(dirname "$0")/lib.sh"

run_container storage-service \
  -p 127.0.0.1:8100:8100 \
  -e STORAGE_SERVICE_CONFIG_TOML=$'[grpc_probe_service]\nenabled = true' \
  "$IMAGE"

probes() {
  wait_grpc storage-service 127.0.0.1:8100
}

probes
settle storage-service
probes

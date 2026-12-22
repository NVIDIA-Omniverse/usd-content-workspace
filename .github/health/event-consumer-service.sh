#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# event-consumer-service: the chart probes gRPC health on the service's gRPC
# port -- the "liveness" service for liveness and the overall status for
# readiness. The image listens on 50052 by default. With the REST API on, the
# service also answers GET /api/v1beta/health on port 8000.
#
# The service connects to RabbitMQ before it serves, so the check runs one
# beside it, with the settings of conformance_tests/docker-compose.yml.

. "$(dirname "$0")/lib.sh"

run_container rabbitmq \
  --health-cmd 'rabbitmq-diagnostics -q ping' \
  --health-interval 5s --health-timeout 5s --health-retries 20 \
  rabbitmq:4.1.3
wait_healthy rabbitmq

run_container event-consumer-service \
  -p 127.0.0.1:50052:50052 \
  -p 127.0.0.1:8000:8000 \
  -e OMNI_EVENTS_RABBITMQ_URI=amqp://guest:guest@rabbitmq:5672 \
  -e OMNI_EVENTS_REST_API_ENABLED=true \
  -e OMNI_EVENTS_PRINCIPAL_SOURCE=disabled \
  -e OMNI_EVENTS_OPENID_ENABLED=false \
  -e OMNI_EVENTS_PERMISSIONS_ENDPOINT= \
  "$IMAGE"

probes() {
  wait_grpc event-consumer-service 127.0.0.1:50052 liveness
  wait_grpc event-consumer-service 127.0.0.1:50052
  wait_http event-consumer-service http://127.0.0.1:8000/api/v1beta/health
}

probes
settle event-consumer-service
probes

#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# thumbnail-service, server target: the chart probes GET /health/live
# (liveness) and GET /health (readiness) on the HTTP port, 3000.
#
# The server connects to its storage gRPC endpoint at startup and exits if it
# cannot, so the check runs a stand-in: nginx accepting plaintext HTTP/2, which
# is enough for the connection to succeed. Event consumption is off, and the
# outbound identity comes from an access-token file with a placeholder token.

. "$(dirname "$0")/lib.sh"

cat > "$HEALTH_DIR/storage-stub.conf" <<'NGINX'
events {}
http {
  server {
    listen 50051;
    http2 on;
    location / {
      return 200;
    }
  }
}
NGINX
cat > "$HEALTH_DIR/token.json" <<'JSON'
{"access_token": "health-check", "expires_on": "2099-01-01T00:00:00Z"}
JSON
chmod 644 "$HEALTH_DIR/storage-stub.conf" "$HEALTH_DIR/token.json"

run_container storage \
  -v "$HEALTH_DIR/storage-stub.conf:/etc/nginx/nginx.conf:ro" \
  nginx:1.29.1-alpine

run_container thumbnail-service \
  -p 127.0.0.1:3000:3000 \
  -v "$HEALTH_DIR/token.json:/var/run/thumbnail/token.json:ro" \
  -e STORAGE_GRPC_ENDPOINT=http://storage:50051 \
  -e 'THUMBNAIL_PATH_TEMPLATE=https://example.blob.core.windows.net/c/{resource_address_md5}/{width}x{height}/{resource_filename}.{output_encoding}' \
  -e THUMBNAIL_SIZES=256x256 \
  -e THUMBNAIL_ENCODING_FORMAT=PNG \
  -e THUMBNAIL_TRANSFORM_TYPE=FIT \
  -e THUMBNAIL_CROP_STRATEGY=CENTER \
  -e THUMBNAIL_QUALITY=85 \
  -e THUMBNAIL_PRESERVE_ASPECT_RATIO=true \
  -e ENABLE_ACCESS_TOKEN_FILE=true \
  -e ACCESS_TOKEN_FILE_PATH=/var/run/thumbnail/token.json \
  -e DISABLE_EVENT_CONSUMPTION=true \
  "$IMAGE"

probes() {
  wait_http thumbnail-service http://127.0.0.1:3000/health/live
  wait_http thumbnail-service http://127.0.0.1:3000/health
}

probes
settle thumbnail-service
probes

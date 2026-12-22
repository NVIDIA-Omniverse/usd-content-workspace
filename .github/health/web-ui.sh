#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Shared by the two web UI checks, which set UI_NAME, UI_CHART and UI_PROBE_PATH
# and source this file.
#
# The UI images serve /var/www/html with the nginx config the Helm chart
# mounts at /usr/local/nginx/conf/nginx.conf; without it nginx serves its own
# welcome page. The check renders that config from the chart, mounts it the
# same way, and probes the chart's probe path. The probe answer must be the
# app's index.html, not the nginx welcome page.

. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

helm template health-check "$UI_CHART" --show-only templates/configmap.yaml \
  | yq '.data["nginx.conf"]' > "$HEALTH_DIR/nginx.conf"
chmod 644 "$HEALTH_DIR/nginx.conf"
echo "::group::nginx.conf rendered from $UI_CHART"
cat "$HEALTH_DIR/nginx.conf"
echo "::endgroup::"

run_container "$UI_NAME" \
  -p 127.0.0.1:8080:8080 \
  -v "$HEALTH_DIR/nginx.conf:/usr/local/nginx/conf/nginx.conf:ro" \
  "$IMAGE"

probes() {
  wait_http "$UI_NAME" "http://127.0.0.1:8080$UI_PROBE_PATH"
  if ! grep -q '<div id="root">' "$HEALTH_DIR/body"; then
    echo "::error::GET $UI_PROBE_PATH did not return the app's index.html"
    return 1
  fi
}

probes
settle "$UI_NAME"
probes

#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# storage-navigator: the chart probes GET /health on port 8080 (helm values.yaml); the
# chart's nginx config answers it with the app's index.html.

UI_NAME=storage-navigator
UI_CHART=examples/navigator-ui/helm/storage-navigator
UI_PROBE_PATH=/health
. "$(dirname "$0")/web-ui.sh"

#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# permission-ui: the chart probes GET / on port 8080 (helm values.yaml).

UI_NAME=permission-ui
UI_CHART=permissions/reference/permission-ui/helm/permission-ui
UI_PROBE_PATH=/
. "$(dirname "$0")/web-ui.sh"

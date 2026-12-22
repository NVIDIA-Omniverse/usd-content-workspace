# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Entry point for ``python -m conformance_tests`` (the container image's)."""

from conformance_tests import run_tests

run_tests()

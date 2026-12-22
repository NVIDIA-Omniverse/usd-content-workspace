# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the conformance tests with ``python -m conformance_tests [args]``.

The container image uses this as its entrypoint: the distroless base has no shell
to run the run-conformance-tests console script through.
"""

from conformance_tests import run_tests

run_tests()

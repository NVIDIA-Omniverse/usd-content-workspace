# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Event Aggregation Service conformance tests.

Run via:
    uv run run-conformance-tests [--wait-for-service] [pytest args...]
or, where the package is installed (as in the container image):
    python -m conformance_tests [--wait-for-service] [pytest args...]
"""

import os
import sys

import pytest

WAIT_FOR_SERVICE_FLAG = "--wait-for-service"


def run_tests() -> None:
    """Entry point for the run-conformance-tests CLI command.

    Arguments are passed through to pytest, except --wait-for-service, which first
    waits for the service's health endpoint (see wait_for_service.py) and exits
    non-zero without running the tests if the service never becomes ready.
    SKIP_OPTIONAL_TESTS=true deselects the tests marked optional.
    """
    import conformance_tests
    from conformance_tests.wait_for_service import wait_for_service

    args = sys.argv[1:]
    if WAIT_FOR_SERVICE_FLAG in args:
        args = [arg for arg in args if arg != WAIT_FOR_SERVICE_FLAG]
        if not wait_for_service():
            sys.exit(1)

    package_dir = os.path.dirname(os.path.abspath(conformance_tests.__file__))
    default_args = [
        package_dir,
        "--tb=short",
        "-v",
        "--junit-xml=reports/conformance-results.xml",
    ]
    # Placed before the caller's arguments, so a caller's own -m wins.
    if os.environ.get("SKIP_OPTIONAL_TESTS", "false").lower() == "true":
        default_args += ["-m", "not optional"]
    os.makedirs("reports", exist_ok=True)
    sys.exit(pytest.main(default_args + args))

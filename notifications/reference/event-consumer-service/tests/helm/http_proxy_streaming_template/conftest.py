# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The rendered routes the HTTPProxy policy tests read, one fixture per render.

Each is rendered once per session, because no test mutates what it returns.
"""

import pytest

from tests.helm.http_proxy_streaming_template.proxy_routes import (
    GRPC_RETRY_COUNT_VALUES_KEY,
    GRPC_STRATEGY_KEY,
    GRPC_UNARY_RETRY_ENABLED_VALUES_KEY,
    OVERRIDE_RETRY_COUNT,
    REST_UNARY_RETRY_COUNT_VALUES_KEY,
    RETRY_COUNT_VALUES_KEY,
    RETRY_ENABLED_VALUES_KEY,
    STRATEGY_KEY,
    UNARY_BLOCK_VALUES_KEY,
    UNARY_RETRY_COUNT_VALUES_KEY,
    UNARY_RETRY_ENABLED_VALUES_KEY,
    UNARY_RETRY_POLICY_VALUES_KEY,
    WEIGHTED_LEAST_REQUEST,
    routes,
)


@pytest.fixture(scope="session")
def default_routes() -> dict[str, dict[str, dict]]:
    """The routes of a stock render. Read-only; shared to avoid re-rendering."""
    return routes()


@pytest.fixture(scope="session")
def wlr_routes() -> dict[str, dict[str, dict]]:
    """Routes with WeightedLeastRequest set fleet-wide. Read-only."""
    return routes(f"{STRATEGY_KEY}={WEIGHTED_LEAST_REQUEST}")


@pytest.fixture(scope="session")
def empty_strategy_routes() -> dict[str, dict[str, dict]]:
    """Routes with the strategy explicitly blanked. Read-only."""
    return routes(f"{STRATEGY_KEY}=")


@pytest.fixture(scope="session")
def grpc_only_wlr_routes() -> dict[str, dict[str, dict]]:
    """Routes with WeightedLeastRequest set on the gRPC proxy only."""
    return routes(f"{GRPC_STRATEGY_KEY}={WEIGHTED_LEAST_REQUEST}")


@pytest.fixture(scope="session")
def raised_count_routes() -> dict[str, dict[str, dict]]:
    """Routes with the retry count raised fleet-wide. Read-only."""
    return routes(f"{RETRY_COUNT_VALUES_KEY}={OVERRIDE_RETRY_COUNT}")


@pytest.fixture(scope="session")
def zero_count_routes() -> dict[str, dict[str, dict]]:
    """Routes with the retry count explicitly set to 0. Read-only."""
    return routes(f"{RETRY_COUNT_VALUES_KEY}=0")


@pytest.fixture(scope="session")
def retries_disabled_routes() -> dict[str, dict[str, dict]]:
    """Routes rendered with the retry policy switched off. Read-only."""
    return routes(f"{RETRY_ENABLED_VALUES_KEY}=false")


@pytest.fixture(scope="session")
def grpc_only_raised_count_routes() -> dict[str, dict[str, dict]]:
    """Routes with the retry count raised on the gRPC proxy only."""
    return routes(f"{GRPC_RETRY_COUNT_VALUES_KEY}={OVERRIDE_RETRY_COUNT}")


@pytest.fixture(scope="session")
def unary_raised_count_routes() -> dict[str, dict[str, dict]]:
    """Routes with the UNARY retry count raised fleet-wide. Read-only."""
    return routes(f"{UNARY_RETRY_COUNT_VALUES_KEY}={OVERRIDE_RETRY_COUNT}")


@pytest.fixture(scope="session")
def rest_only_unary_raised_count_routes() -> dict[str, dict[str, dict]]:
    """Routes with the unary retry count raised on the REST proxy only."""
    return routes(f"{REST_UNARY_RETRY_COUNT_VALUES_KEY}={OVERRIDE_RETRY_COUNT}")


@pytest.fixture(scope="session")
def unary_zero_count_routes() -> dict[str, dict[str, dict]]:
    """Routes with the unary retry count explicitly set to 0. Read-only."""
    return routes(f"{UNARY_RETRY_COUNT_VALUES_KEY}=0")


@pytest.fixture(scope="session")
def grpc_only_unary_retries_disabled_routes() -> dict[str, dict[str, dict]]:
    """Routes with the unary retry policy switched off on gRPC only."""
    return routes(f"{GRPC_UNARY_RETRY_ENABLED_VALUES_KEY}=false")


@pytest.fixture(scope="session")
def no_unary_block_routes() -> dict[str, dict[str, dict]]:
    """Routes rendered with the whole httpProxy.unary block blanked."""
    return routes(f"{UNARY_BLOCK_VALUES_KEY}=null")


@pytest.fixture(scope="session")
def no_unary_retry_policy_routes() -> dict[str, dict[str, dict]]:
    """Routes rendered with httpProxy.unary.retryPolicy blanked."""
    return routes(f"{UNARY_RETRY_POLICY_VALUES_KEY}=null")


@pytest.fixture(scope="session")
def unary_retries_disabled_routes() -> dict[str, dict[str, dict]]:
    """Routes with only the UNARY retry policy switched off. Read-only."""
    return routes(f"{UNARY_RETRY_ENABLED_VALUES_KEY}=false")


@pytest.fixture(scope="session")
def all_retries_disabled_routes() -> dict[str, dict[str, dict]]:
    """Routes with BOTH retry off-switches thrown. Read-only."""
    return routes(
        f"{RETRY_ENABLED_VALUES_KEY}=false",
        f"{UNARY_RETRY_ENABLED_VALUES_KEY}=false",
    )

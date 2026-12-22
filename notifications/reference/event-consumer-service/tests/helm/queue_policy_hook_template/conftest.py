# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read-only render fixtures the queue policy hook Job's test modules share.

Each is rendered once per session, because no test mutates what it returns.
"""

import pytest

from tests.helm.queue_policy_hook_template.hook_render import (
    DLQ_OPTIONAL_SET,
    literal_env,
)


@pytest.fixture(scope="session")
def hook_env() -> dict[str, str]:
    """Literal env of the stock enabled render. Read-only across these tests."""
    return literal_env()


@pytest.fixture(scope="session")
def dlq_env_with_every_row() -> dict[str, str]:
    """Literal env of a render with both optional dead-letter bounds set."""
    return literal_env(*DLQ_OPTIONAL_SET)

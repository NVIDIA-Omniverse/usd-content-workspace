# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The settings tests' shared fixture."""

import pytest

from tests.conftest import reset_env_vars


@pytest.fixture(autouse=True)
def reset_settings():
    """
    Put the settings back to normal after tests
    """
    reset_env_vars()
    yield
    reset_env_vars()

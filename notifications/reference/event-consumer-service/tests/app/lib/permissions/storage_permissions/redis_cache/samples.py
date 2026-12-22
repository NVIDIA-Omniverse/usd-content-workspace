# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The cache scope and directory shared by the ``redis_cache`` tests."""

from tests.fixtures.cache_scope import CACHE_SCOPE, CACHE_SCOPE_KEY

#: What every key in these tests is namespaced by: the broker queue name
#: plus the presenting principal's reference. Spelled as the real thing --
#: a queue-only stand-in would let the key tests pass whether or not the
#: principal component reaches the key at all, which is the property the
#: whole design turns on.
SCOPE = CACHE_SCOPE
SCOPE_KEY = CACHE_SCOPE_KEY
DIR_PATH = "/projects/alpha"

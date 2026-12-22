# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import pytest
from conformance_tests.steps.utils.route_patterns import (
    compile_wildcard_pattern,
    pattern_matches,
)


@pytest.mark.parametrize(
    ("pattern", "address", "expected"),
    [
        # A trailing '**' matches the prefix itself and everything beneath it.
        ("https://a.blob.core.windows.net/**", "https://a.blob.core.windows.net/c/scene.usd", True),
        ("https://a.blob.core.windows.net/**", "https://a.blob.core.windows.net/", True),
        ("https://a.blob.core.windows.net/**", "https://b.blob.core.windows.net/c/scene.usd", False),
        # A single '*' matches exactly one identifier segment, at any position before the end.
        ("https://*.s3.*.amazonaws.com/my-bucket/**", "https://a.s3.us-east-1.amazonaws.com/my-bucket/x.usd", True),
        ("https://*.s3.*.amazonaws.com/my-bucket/**", "https://a.s3.us-east-1.amazonaws.com/other/x.usd", False),
        ("https://*.blob.core.windows.net/**", "https://a.b.blob.core.windows.net/c", False),
        ("https://*.blob.core.windows.net/**", "https://.blob.core.windows.net/c", False),
        ("https://*_x.example.com/**", "https://my-host_x.example.com/f", True),
        # Without a trailing '**' a pattern matches only the exact address.
        ("https://a.example.com/scene.usd", "https://a.example.com/scene.usd", True),
        ("https://a.example.com/scene.usd", "https://a.example.com/scene.usda", False),
        ("https://a.example.com/", "https://a.example.com/scene.usd", False),
        # Regex metacharacters in the literal part are matched literally.
        ("https://a.example.com/x+y(1)/**", "https://a.example.com/x+y(1)/z", True),
        ("https://a.example.com/**", "https://aXexample.com/z", False),
    ],
)
def test_pattern_matches(pattern, address, expected):
    assert pattern_matches(pattern, address) is expected


@pytest.mark.parametrize(
    "pattern",
    [
        "",
        "https://**.amazonaws.com/",  # '**' before the end
        "https://**.amazonaws.com/**",
        "https://a.example.com/***",  # three adjacent stars
        "https://a.**b.example.com/**",
        "https://a**/x",  # adjacent stars in the body
    ],
)
def test_invalid_patterns_are_rejected(pattern):
    with pytest.raises(ValueError):
        compile_wildcard_pattern(pattern)


@pytest.mark.parametrize(
    "pattern",
    [
        "https://*.s3.*.amazonaws.com/**",
        "https://*.s3-*.amazonaws.com/**",
        "omniverse-identity://fileservice/**",
        "file-storage://fileservice/",
        "https://a.example.com/scene.usd",
    ],
)
def test_valid_patterns_are_accepted(pattern):
    compile_wildcard_pattern(pattern)

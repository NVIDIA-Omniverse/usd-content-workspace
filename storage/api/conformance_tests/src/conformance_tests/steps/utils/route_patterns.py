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

"""Matcher for the ``Route.wildcard_pattern`` grammar advertised by ``CapabilitiesService.ListRoutes``.

The grammar is defined on the ``Route`` message of the capabilities proto and the ``Route`` schema of the
capabilities OpenAPI document:

* A single ``*`` matches exactly one identifier segment, ``[a-zA-Z0-9_-]+``, and may appear at several
  positions before the end of the pattern.
* Two ``*`` must never be adjacent, because ``**`` is reserved for the trailing token.
* A trailing ``**`` matches any substring (all sub-URLs under the prefix). Without it a pattern matches only
  the exact resource address.
"""

import re

_SEGMENT = r"[A-Za-z0-9_-]+"


def compile_wildcard_pattern(pattern: str) -> "re.Pattern[str]":
    """Compile a route wildcard pattern into an anchored regular expression.

    Raises:
        ValueError: if the pattern is empty, has two adjacent '*', or has '**' anywhere but at its end.
    """
    if not pattern:
        raise ValueError("a route wildcard pattern must not be empty")
    has_tail = pattern.endswith("**")
    body = pattern[:-2] if has_tail else pattern
    if "**" in body or (has_tail and body.endswith("*")):
        raise ValueError(f"two '*' must not be adjacent, '**' is only allowed at the end: {pattern!r}")
    regex = "".join(_SEGMENT if part == "*" else re.escape(part) for part in re.split(r"(\*)", body) if part)
    return re.compile("^" + regex + ("(.*)" if has_tail else "") + "$", re.DOTALL)


def pattern_matches(pattern: str, address: str) -> bool:
    """Return True when the resource address is matched by the route wildcard pattern."""
    return compile_wildcard_pattern(pattern).match(address) is not None

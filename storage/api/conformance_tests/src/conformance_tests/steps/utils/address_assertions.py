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
"""The one assertion for the plain-vs-versioned resource address split.

ResourceInfo.resource_address is always the plain, unversioned address -- the form Write, Delete and Move
accept -- and the exact instance is reported separately in versioned_resource_address. Stat, a pinned
ReadFromAddress and every EnumerateVersions entry are all reached with or about a versioned address, so each
of them is a place where an implementation can accidentally pass the versioned form through. They share this
check rather than each growing their own copy.
"""

import re

# Version suffixes used by the storage services under test: the example service and Nucleus append ";<n>",
# object stores carry the version in a query parameter.
_VERSION_SUFFIXES = (
    re.compile(r";[0-9]+$"),
    re.compile(r"[?&]version-?[Ii]d="),
)


def assert_plain_and_versioned_addresses(plain, versioned, what: str) -> None:
    """Assert the plain/versioned split on one pair of reported addresses.

    Args:
        plain: the reported resource_address, which must be the unversioned form.
        versioned: the reported versioned_resource_address, or None when the backend has no versions.
        what: the operation being checked, used in the assertion messages.
    """
    assert plain, f"{what} must report a plain resource_address"
    for pattern in _VERSION_SUFFIXES:
        assert not pattern.search(plain), (
            f"{what} must report the plain address a later write/delete/move can take in resource_address, "
            f"got the versioned form {plain}"
        )
    if versioned:
        assert versioned != plain, f"{what}: versioned_resource_address must name the instance, not repeat the plain address"
        assert versioned.startswith(plain), f"{what}: versioned_resource_address {versioned} must extend the plain address {plain}"

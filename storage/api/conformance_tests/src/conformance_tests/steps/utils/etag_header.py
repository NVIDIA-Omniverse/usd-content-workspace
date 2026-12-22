# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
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
"""The v1beta2 REST etag headers.

The v1beta2 etag is a strong entity-tag in RFC 9110 syntax, quotes included, and it is the same string on both
transports, in the x-nvidia-omniverse-storage-etag response header and in every JSON body field
(ResourceInfo.etag). Conditional requests send it back unchanged in the if_match_etag, if_match_source_etag and
if_match_destination_etag query parameters. v1beta2 does not use the standard ETag / If-Match headers. The steps
keep the etag in scenario state exactly as the service reported it.
"""

import re

ETAG_HEADER = "x-nvidia-omniverse-storage-etag"

# entity-tag = [ weak ] opaque-tag; opaque-tag = DQUOTE *etagc DQUOTE; etagc = %x21 / %x23-7E / obs-text
_STRONG_ENTITY_TAG = re.compile(r'"[\x21\x23-\x7e\x80-\xff]*"')


def assert_strong_etag(value, what: str) -> None:
    """Assert that a reported etag is a strong entity-tag (RFC 9110 section 8.8.3): present, quoted, never weak."""
    assert value, f"{what} must report an etag"
    assert not value.startswith("W/"), f"{what} must report a strong etag, got a weak entity-tag: {value!r}"
    assert _STRONG_ENTITY_TAG.fullmatch(value), f"{what} must report a quoted entity-tag (RFC 9110), got {value!r}"


def etag_from_headers(headers) -> str:
    """The etag in a v1beta2 response's x-nvidia-omniverse-storage-etag header, which must be a strong entity-tag."""
    value = headers.get(ETAG_HEADER)
    assert_strong_etag(value, f"the {ETAG_HEADER} header")
    return value

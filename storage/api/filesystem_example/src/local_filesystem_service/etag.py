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
"""Single source of truth for FileObject ETag derivation.

The ETag is derived from an opaque resource identity so it is a stable per-version validator that changes
exactly when the underlying instance changes. It is a strong entity-tag as RFC 9110 section 8.8.3 defines it,
quotes included, so the same value travels in the ETag header, the JSON bodies and the gRPC messages. Both the
gRPC and REST services import this so ETags are byte-for-byte identical across transports.
"""

import hashlib


def etag_for_identity(encoded_identity: str) -> str:
    """Derive a stable per-version strong ETag, quotes included, from an opaque resource identity.

    Usable unchanged as if_match_etag and in the If-Match header.

    sha256 truncated to 32 hex characters, not md5: this helper is on the hot path of Stat, ReadFromAddress,
    Write, conditional Delete, Enumerate, EnumerateVersions, Copy and Move on both transports, and on a
    FIPS-enforcing build hashlib.md5() raises ValueError, which would turn every one of those into an
    INTERNAL/500. The ETag is an opacity-preserving validator, not a security primitive, but a weak-hash call
    on a hot path is also a standing SAST finding -- neither is worth carrying for a value whose only
    requirement is to be a stable function of the identity.
    """
    return '"' + hashlib.sha256(encoded_identity.encode("utf-8")).hexdigest()[:32] + '"'

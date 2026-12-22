// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

pub mod v1alpha;
pub mod v1beta;

/// The route patterns that legitimately carry an inner wildcard: the AWS S3 and Azure Blob
/// "everything" templates a router advertises for a whole endpoint family (see
/// `RegexSelector::try_from_s3_endpoints` / `try_from_azure_endpoints` in
/// `backend::router::selector`). They match a family of hosts rather than naming a single resource,
/// so [`get_concrete_pattern_prefix`] keeps them unevaluated. Every other route the router advertises
/// is a concrete `<endpoint-prefix>/**` or, for Azure, `<container-address>/**`.
///
/// This is the closed set a `debug_assert!` checks against, so a new wildcard route shape that the
/// trailing-`**` suffix rule would silently misclassify is caught early in debug builds and tests
/// rather than leaking an unintended visibility decision in production.
const WELL_KNOWN_WILDCARD_ROUTES: [&str; 3] = [
    "https://*.s3.*.amazonaws.com/**",
    "https://*.s3-*.amazonaws.com/**",
    "https://*.blob.core.windows.net/**",
];

/// Get the folder address a route wildcard pattern covers, unless the pattern has inner wildcards.
fn get_concrete_pattern_prefix(pattern: &str) -> Option<&str> {
    // Every advertised route is `<prefix>/**`. Strip the trailing `**`; a pattern that
    // then still carries a `*` matches a whole endpoint family and names no single resource.
    let Some(prefix) = pattern.strip_suffix("**").filter(|prefix| !prefix.contains('*')) else {
        // The only patterns that reach here are the well-known AWS/Azure everything-templates.
        // Assert that, so a new route shape this rule would keep unevaluated -- and thus hide from,
        // or wrongly surface to, a caller -- is caught early rather than silently.
        debug_assert!(WELL_KNOWN_WILDCARD_ROUTES.contains(&pattern));

        return None;
    };

    Some(prefix)
}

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

use std::borrow::Cow;

use regex_automata::{
    dfa::{dense, Automaton, OverlappingState},
    util::syntax,
    Input, MatchKind,
};
use snafu::{IntoError, Location, Snafu};
use tracing::{info, warn};

use crate::{
    backend::router::Match,
    common::{
        endpoint::EndpointUrl,
        error::PrettyPrintErrorExt,
        routing::{
            az_blob_any_uri_regex, az_blob_object_uri_regex, az_blob_route_regex, s3_any_uri_regex,
            s3_object_uri_regex, s3_route_regex, WELL_KNOWN_AZ_BLOB_ANY_URI_REGEX, WELL_KNOWN_AZ_BLOB_OBJECT_URI_REGEX,
            WELL_KNOWN_S3_ANY_URI_REGEX, WELL_KNOWN_S3_OBJECT_URI_REGEX,
        },
    },
};

const AZ_BLOB_WILDCARD_ROUTE: &str = "https://*.blob.core.windows.net/**";
const S3_WILDCARD_ROUTES: [&str; 2] = ["https://*.s3.*.amazonaws.com/**", "https://*.s3-*.amazonaws.com/**"];

#[derive(Debug, Snafu)]
#[snafu(module, context(suffix(false)))]
pub enum BuildError {
    #[snafu(display("failed to create a pattern matcher"))]
    RegexCreate {
        source: Box<dyn std::error::Error + Send + Sync>,
        #[snafu(provide, implicit)]
        location: Location,
    },
}

/// A routed endpoint with its advertising options. A hidden endpoint is served as usual, it is
/// just not listed on the respective capability.
#[derive(Debug, Clone, Copy)]
pub struct RegexSelectorRoute<T> {
    pub endpoint: T,
    pub show_tla: bool,
    pub show_route: bool,
}

#[derive(Debug, Clone)]
pub struct RegexSelector {
    request_lookup: PatternLookup<RequestLookupRule>,
    response_lookup: PatternLookup<ResponseLookupRule>,
}

impl RegexSelector {
    /// Create a selector for a set of azure endpoints.
    ///
    /// When `allow_unconfigured_endpoints` is set, requests to any `*.blob.core.windows.net`
    /// account are routed to this backend and the wildcard route covering them is advertised;
    /// otherwise only explicitly configured endpoints match and everything else falls through
    /// to the dummy backend.
    ///
    /// The routes of a visible account are advertised regardless of the account's routes
    /// granularity.
    pub fn try_from_azure_endpoints(
        routes: impl IntoIterator<Item = RegexSelectorRoute<impl AsRef<EndpointUrl>>>,
        allow_unconfigured_endpoints: bool,
    ) -> Result<Self, BuildError> {
        let (request_patterns, response_patterns) = if allow_unconfigured_endpoints {
            (
                vec![
                    (
                        Cow::Borrowed(WELL_KNOWN_AZ_BLOB_ANY_URI_REGEX),
                        RequestLookupRule::FolderOrObject,
                    ),
                    (
                        Cow::Borrowed(WELL_KNOWN_AZ_BLOB_OBJECT_URI_REGEX),
                        RequestLookupRule::Object,
                    ),
                ],
                vec![(
                    Cow::Owned(get_exact_pattern(AZ_BLOB_WILDCARD_ROUTE)),
                    ResponseLookupRule::Route,
                )],
            )
        } else {
            Default::default()
        };

        let endpoint_patterns = routes.into_iter().map(|route| {
            let endpoint = route.endpoint.as_ref();

            EndpointPatterns {
                folder: az_blob_any_uri_regex(endpoint.scheme(), endpoint.hostname_port()),
                object: az_blob_object_uri_regex(endpoint.scheme(), endpoint.hostname_port()),
                top_level_address: route
                    .show_tla
                    .then(|| az_blob_any_uri_regex(endpoint.scheme(), endpoint.hostname_port())),
                route: route
                    .show_route
                    .then(|| az_blob_route_regex(endpoint.scheme(), endpoint.hostname_port())),
            }
        });
        let selector = Self::try_from_endpoint_patterns(request_patterns, response_patterns, endpoint_patterns)?;
        info!(
            routing_table_memory_usage = selector.request_lookup.memory_usage(),
            visibility_filter_memory_usage = selector.response_lookup.memory_usage(),
            "azure blob routing table created"
        );

        Ok(selector)
    }

    /// Create a selector for a set of s3 endpoints.
    ///
    /// When `allow_unconfigured_endpoints` is set, requests to any `*.amazonaws.com` bucket are
    /// routed to this backend and the wildcard routes covering them are advertised; otherwise
    /// only explicitly configured endpoints match and everything else falls through to the
    /// dummy backend.
    pub fn try_from_s3_endpoints(
        routes: impl IntoIterator<Item = RegexSelectorRoute<impl AsRef<EndpointUrl>>>,
        allow_unconfigured_endpoints: bool,
    ) -> Result<Self, BuildError> {
        let (request_patterns, response_patterns) = if allow_unconfigured_endpoints {
            (
                vec![
                    (
                        Cow::Borrowed(WELL_KNOWN_S3_ANY_URI_REGEX),
                        RequestLookupRule::FolderOrObject,
                    ),
                    (Cow::Borrowed(WELL_KNOWN_S3_OBJECT_URI_REGEX), RequestLookupRule::Object),
                ],
                S3_WILDCARD_ROUTES
                    .map(|route| (Cow::Owned(get_exact_pattern(route)), ResponseLookupRule::Route))
                    .into(),
            )
        } else {
            Default::default()
        };

        let endpoint_patterns = routes.into_iter().map(|route| {
            let endpoint = route.endpoint.as_ref();

            EndpointPatterns {
                folder: s3_any_uri_regex(endpoint.scheme(), endpoint.hostname_port(), endpoint.path()),
                object: s3_object_uri_regex(endpoint.scheme(), endpoint.hostname_port(), endpoint.path()),
                top_level_address: route
                    .show_tla
                    .then(|| s3_any_uri_regex(endpoint.scheme(), endpoint.hostname_port(), endpoint.path())),
                route: route
                    .show_route
                    .then(|| s3_route_regex(endpoint.scheme(), endpoint.hostname_port(), endpoint.path())),
            }
        });
        let selector = Self::try_from_endpoint_patterns(request_patterns, response_patterns, endpoint_patterns)?;
        info!(
            routing_table_memory_usage = selector.request_lookup.memory_usage(),
            visibility_filter_memory_usage = selector.response_lookup.memory_usage(),
            "s3 routing table created"
        );

        Ok(selector)
    }

    fn try_from_endpoint_patterns(
        mut request_patterns: Vec<(Cow<'static, str>, RequestLookupRule)>,
        mut response_patterns: Vec<(Cow<'static, str>, ResponseLookupRule)>,
        endpoint_patterns: impl IntoIterator<Item = EndpointPatterns>,
    ) -> Result<Self, BuildError> {
        for patterns in endpoint_patterns {
            request_patterns.push((Cow::Owned(patterns.folder), RequestLookupRule::FolderOrObject));
            request_patterns.push((Cow::Owned(patterns.object), RequestLookupRule::Object));
            if let Some(pattern) = patterns.top_level_address {
                response_patterns.push((Cow::Owned(pattern), ResponseLookupRule::TopLevelAddress));
            }
            if let Some(pattern) = patterns.route {
                response_patterns.push((Cow::Owned(pattern), ResponseLookupRule::Route));
            }
        }

        Ok(Self {
            request_lookup: PatternLookup::try_new(request_patterns)?,
            response_lookup: PatternLookup::try_new(response_patterns)?,
        })
    }
}

impl Match for RegexSelector {
    fn match_resource_address(&self, value: &str) -> bool {
        self.request_lookup
            .matches(value, |rule| matches!(rule, RequestLookupRule::Object))
    }

    fn match_resource_identity(&self, value: &str) -> bool {
        self.request_lookup
            .matches(value, |rule| matches!(rule, RequestLookupRule::Object))
    }

    fn match_folder_address(&self, value: &str) -> bool {
        self.request_lookup.matches(value, |_| true)
    }

    fn filter_top_level_address(&self, address: &str) -> bool {
        self.response_lookup
            .matches(address, |rule| matches!(rule, ResponseLookupRule::TopLevelAddress))
    }

    fn filter_route(&self, pattern: &str) -> bool {
        self.response_lookup
            .matches(pattern, |rule| matches!(rule, ResponseLookupRule::Route))
    }
}

/// The patterns of a configured endpoint.
struct EndpointPatterns {
    /// Matches the folder or object addresses under the endpoint.
    folder: String,
    /// Matches the object addresses under the endpoint.
    object: String,
    /// Matches the top-level addresses of the endpoint, if they are visible.
    top_level_address: Option<String>,
    /// Matches the routes the backend advertises for the endpoint, if they are visible.
    route: Option<String>,
}

/// A set of patterns, each with a rule telling what a match against it means.
#[derive(Debug, Clone)]
struct PatternLookup<R> {
    dfa: dense::DFA<Vec<u32>>,
    rules: Vec<R>,
}

impl<R> PatternLookup<R> {
    fn try_new(patterns: impl IntoIterator<Item = (impl AsRef<str>, R)>) -> Result<Self, BuildError> {
        let (patterns, rules): (Vec<_>, Vec<_>) = patterns.into_iter().unzip();

        Ok(Self {
            dfa: build_dfa(&patterns)?,
            rules,
        })
    }

    fn memory_usage(&self) -> usize {
        self.dfa.memory_usage()
    }

    fn matches(&self, value: &str, accepts: impl Fn(&R) -> bool) -> bool {
        let input = Input::new(value);
        let mut state = OverlappingState::start();

        loop {
            if let Err(error) = self.dfa.try_search_overlapping_fwd(&input, &mut state) {
                warn!(error = %error.pretty(), "pattern matching failed");

                return false;
            }

            let Some(matched) = state.get_match() else {
                return false;
            };

            if accepts(&self.rules[matched.pattern().as_usize()]) {
                return true;
            }
        }
    }
}

#[derive(Debug, Clone, Copy)]
enum RequestLookupRule {
    Object,
    FolderOrObject,
}

/// A visible item listed on a capability.
#[derive(Debug, Clone, Copy)]
enum ResponseLookupRule {
    TopLevelAddress,
    Route,
}

fn build_dfa(patterns: &[impl AsRef<str>]) -> Result<dense::DFA<Vec<u32>>, BuildError> {
    if patterns.is_empty() {
        return dense::DFA::never_match().map_err(|source| build_error::RegexCreate.into_error(Box::new(source)));
    }

    dense::Builder::new()
        .configure(dense::Config::new().minimize(true).match_kind(MatchKind::All))
        .syntax(syntax::Config::new().unicode(false))
        .build_many(patterns)
        .map_err(|source| build_error::RegexCreate.into_error(Box::new(source)))
}

fn get_exact_pattern(value: &str) -> String {
    format!(r"\A{}\z", regex::escape(value))
}

#[cfg(test)]
mod tests {
    use rstest::{fixture, rstest};

    use super::{RegexSelector, RegexSelectorRoute};
    use crate::{backend::router::Match, common::endpoint::EndpointUrl};

    fn shown(endpoint: EndpointUrl) -> RegexSelectorRoute<EndpointUrl> {
        RegexSelectorRoute {
            endpoint,
            show_tla: true,
            show_route: true,
        }
    }

    #[fixture]
    fn az_selector(#[default(false)] allow_unconfigured_endpoints: bool) -> RegexSelector {
        RegexSelector::try_from_azure_endpoints(
            [shown(
                EndpointUrl::parse_azure_blob_endpoint_url("https://account.example").unwrap(),
            )],
            allow_unconfigured_endpoints,
        )
        .unwrap()
    }

    #[fixture]
    fn s3_selector(#[default(false)] allow_unconfigured_endpoints: bool) -> RegexSelector {
        RegexSelector::try_from_s3_endpoints(
            [shown(
                EndpointUrl::parse_s3_endpoint_url("https://storage.example/bucket").unwrap(),
            )],
            allow_unconfigured_endpoints,
        )
        .unwrap()
    }

    #[fixture]
    fn advertised_selector() -> RegexSelector {
        RegexSelector::try_from_s3_endpoints(
            [
                shown(EndpointUrl::parse_s3_endpoint_url("https://shown.s3.us-west-2.amazonaws.com").unwrap()),
                RegexSelectorRoute {
                    endpoint: EndpointUrl::parse_s3_endpoint_url("https://unlisted.s3.us-west-2.amazonaws.com")
                        .unwrap(),
                    show_tla: false,
                    show_route: true,
                },
                RegexSelectorRoute {
                    endpoint: EndpointUrl::parse_s3_endpoint_url("https://hidden.s3.us-west-2.amazonaws.com").unwrap(),
                    show_tla: false,
                    show_route: false,
                },
            ],
            true,
        )
        .unwrap()
    }

    fn overlapping_selector(reverse_rules: bool) -> RegexSelector {
        let mut routes = [
            RegexSelectorRoute {
                endpoint: EndpointUrl::parse_s3_endpoint_url("https://storage.example").unwrap(),
                show_tla: false,
                show_route: false,
            },
            shown(EndpointUrl::parse_s3_endpoint_url("https://storage.example/bucket").unwrap()),
        ];
        if reverse_rules {
            routes.reverse();
        }

        RegexSelector::try_from_s3_endpoints(routes, false).unwrap()
    }

    #[rstest]
    #[case("https://account.example/container", RegexSelector::match_folder_address)]
    #[case("https://account.example/container/", RegexSelector::match_folder_address)]
    #[case("https://account.example/container/object", RegexSelector::match_resource_address)]
    #[case("https://account.example/container/object", RegexSelector::match_resource_identity)]
    fn test_configured_azure_resource_matches(
        az_selector: RegexSelector,
        #[case] uri: &str,
        #[case] matches: fn(&RegexSelector, &str) -> bool,
    ) {
        assert!(matches(&az_selector, uri));
    }

    #[rstest]
    #[case("https://account.example/container", RegexSelector::match_resource_address)]
    #[case("https://account.example/container", RegexSelector::match_resource_identity)]
    #[case("https://other.blob.core.windows.net/container", RegexSelector::match_folder_address)]
    #[case(
        "https://other.blob.core.windows.net/container/object",
        RegexSelector::match_resource_address
    )]
    fn test_unmatched_azure_resource_does_not_match(
        az_selector: RegexSelector,
        #[case] uri: &str,
        #[case] matches: fn(&RegexSelector, &str) -> bool,
    ) {
        assert!(!matches(&az_selector, uri));
    }

    #[rstest]
    #[case("https://storage.example/bucket", RegexSelector::match_folder_address)]
    #[case("https://storage.example/bucket/", RegexSelector::match_folder_address)]
    #[case("https://storage.example/bucket/object", RegexSelector::match_resource_address)]
    #[case("https://storage.example/bucket/object", RegexSelector::match_resource_identity)]
    fn test_configured_s3_resource_matches(
        s3_selector: RegexSelector,
        #[case] uri: &str,
        #[case] matches: fn(&RegexSelector, &str) -> bool,
    ) {
        assert!(matches(&s3_selector, uri));
    }

    #[rstest]
    #[case("https://storage.example/bucket", RegexSelector::match_resource_address)]
    #[case("https://storage.example/bucket", RegexSelector::match_resource_identity)]
    #[case("https://other.s3.us-west-2.amazonaws.com", RegexSelector::match_folder_address)]
    #[case(
        "https://other.s3.us-west-2.amazonaws.com/object",
        RegexSelector::match_resource_address
    )]
    fn test_unmatched_s3_resource_does_not_match(
        s3_selector: RegexSelector,
        #[case] uri: &str,
        #[case] matches: fn(&RegexSelector, &str) -> bool,
    ) {
        assert!(!matches(&s3_selector, uri));
    }

    #[rstest]
    #[case("https://other.blob.core.windows.net/container", RegexSelector::match_folder_address)]
    #[case(
        "https://other.blob.core.windows.net/container/",
        RegexSelector::match_folder_address
    )]
    #[case(
        "https://other.blob.core.windows.net/container/object",
        RegexSelector::match_resource_address
    )]
    #[case(
        "https://other.blob.core.windows.net/container/object",
        RegexSelector::match_resource_identity
    )]
    fn test_unconfigured_azure_resource_matches_when_allowed(
        #[with(true)] az_selector: RegexSelector,
        #[case] uri: &str,
        #[case] matches: fn(&RegexSelector, &str) -> bool,
    ) {
        assert!(matches(&az_selector, uri));
    }

    #[rstest]
    #[case(
        "https://other.blob.core.windows.net/container",
        RegexSelector::match_resource_address
    )]
    #[case(
        "https://other.blob.core.windows.net/container",
        RegexSelector::match_resource_identity
    )]
    #[case(
        "https://other.blob.core.windows.net/container",
        RegexSelector::filter_top_level_address
    )]
    fn test_unconfigured_azure_root_does_not_match_object_or_visible_address(
        #[with(true)] az_selector: RegexSelector,
        #[case] uri: &str,
        #[case] matches: fn(&RegexSelector, &str) -> bool,
    ) {
        assert!(!matches(&az_selector, uri));
    }

    #[rstest]
    #[case("https://other.s3.us-west-2.amazonaws.com", RegexSelector::match_folder_address)]
    #[case("https://other.s3.us-west-2.amazonaws.com/", RegexSelector::match_folder_address)]
    #[case(
        "https://other.s3.us-west-2.amazonaws.com/object",
        RegexSelector::match_resource_address
    )]
    #[case(
        "https://other.s3.us-west-2.amazonaws.com/object",
        RegexSelector::match_resource_identity
    )]
    fn test_unconfigured_s3_resource_matches_when_allowed(
        #[with(true)] s3_selector: RegexSelector,
        #[case] uri: &str,
        #[case] matches: fn(&RegexSelector, &str) -> bool,
    ) {
        assert!(matches(&s3_selector, uri));
    }

    #[rstest]
    #[case("https://other.s3.us-west-2.amazonaws.com", RegexSelector::match_resource_address)]
    #[case("https://other.s3.us-west-2.amazonaws.com", RegexSelector::match_resource_identity)]
    #[case("https://other.s3.us-west-2.amazonaws.com", RegexSelector::filter_top_level_address)]
    fn test_unconfigured_s3_root_does_not_match_object_or_visible_address(
        #[with(true)] s3_selector: RegexSelector,
        #[case] uri: &str,
        #[case] matches: fn(&RegexSelector, &str) -> bool,
    ) {
        assert!(!matches(&s3_selector, uri));
    }

    #[test]
    fn test_without_endpoints_matches_nothing() {
        let selector =
            RegexSelector::try_from_s3_endpoints(std::iter::empty::<RegexSelectorRoute<EndpointUrl>>(), false).unwrap();

        assert!(!selector.match_folder_address("https://bucket.s3.us-west-2.amazonaws.com"));
    }

    #[rstest]
    fn test_unconfigured_azure_wildcard_is_advertised(#[with(true)] az_selector: RegexSelector) {
        assert!(az_selector.filter_route("https://*.blob.core.windows.net/**"));
    }

    #[rstest]
    #[case("https://account.example/**")]
    #[case("https://account.example/container/**")]
    fn test_configured_azure_account_routes_are_advertised(az_selector: RegexSelector, #[case] pattern: &str) {
        assert!(az_selector.filter_route(pattern));
    }

    #[test]
    fn test_azure_account_hidden_from_routes_does_not_route_containers() {
        let selector = RegexSelector::try_from_azure_endpoints(
            [
                RegexSelectorRoute {
                    endpoint: EndpointUrl::parse_azure_blob_endpoint_url("https://unlisted.example").unwrap(),
                    show_tla: false,
                    show_route: true,
                },
                RegexSelectorRoute {
                    endpoint: EndpointUrl::parse_azure_blob_endpoint_url("https://hidden.example").unwrap(),
                    show_tla: false,
                    show_route: false,
                },
            ],
            true,
        )
        .unwrap();

        assert!(selector.filter_route("https://unlisted.example/container/**"));
        assert!(!selector.filter_route("https://hidden.example/**"));
        assert!(!selector.filter_route("https://hidden.example/container/**"));
    }

    #[rstest]
    fn test_configured_s3_endpoint_route_is_advertised(s3_selector: RegexSelector) {
        assert!(s3_selector.filter_route("https://storage.example/bucket/**"));
    }

    #[rstest]
    #[case("https://*.s3.*.amazonaws.com/**")]
    #[case("https://*.s3-*.amazonaws.com/**")]
    fn test_unconfigured_s3_wildcards_are_advertised(#[with(true)] s3_selector: RegexSelector, #[case] pattern: &str) {
        assert!(s3_selector.filter_route(pattern));
    }

    #[rstest]
    fn test_shown_endpoint_is_visible(advertised_selector: RegexSelector) {
        assert!(advertised_selector.filter_top_level_address("https://shown.s3.us-west-2.amazonaws.com"));
    }

    #[rstest]
    #[case("https://unlisted.s3.us-west-2.amazonaws.com")]
    #[case("https://hidden.s3.us-west-2.amazonaws.com")]
    fn test_hidden_endpoint_is_not_visible(advertised_selector: RegexSelector, #[case] uri: &str) {
        assert!(!advertised_selector.filter_top_level_address(uri));
    }

    #[rstest]
    #[case("https://unlisted.s3.us-west-2.amazonaws.com/object")]
    #[case("https://hidden.s3.us-west-2.amazonaws.com/object")]
    fn test_hidden_endpoint_is_routed(advertised_selector: RegexSelector, #[case] uri: &str) {
        assert!(advertised_selector.match_resource_address(uri));
    }

    #[rstest]
    #[case("https://*.s3.*.amazonaws.com/**")]
    #[case("https://*.s3-*.amazonaws.com/**")]
    #[case("https://shown.s3.us-west-2.amazonaws.com/**")]
    #[case("https://unlisted.s3.us-west-2.amazonaws.com/**")]
    fn test_only_shown_routes_are_advertised(advertised_selector: RegexSelector, #[case] pattern: &str) {
        assert!(advertised_selector.filter_route(pattern));
    }

    #[test]
    fn test_all_hidden_endpoints_advertise_no_routes() {
        let selector = RegexSelector::try_from_s3_endpoints(
            [RegexSelectorRoute {
                endpoint: EndpointUrl::parse_s3_endpoint_url("https://hidden.s3.us-west-2.amazonaws.com").unwrap(),
                show_tla: false,
                show_route: false,
            }],
            false,
        )
        .unwrap();

        assert!(!selector.filter_route("https://hidden.s3.us-west-2.amazonaws.com/**"));
    }

    #[rstest]
    #[case(false)]
    #[case(true)]
    fn test_overlapping_visible_route_matches(#[case] reverse_rules: bool) {
        let selector = overlapping_selector(reverse_rules);

        assert!(selector.filter_top_level_address("https://storage.example/bucket"));
        assert!(selector.filter_route("https://storage.example/bucket/**"));
    }

    #[rstest]
    #[case(false)]
    #[case(true)]
    fn test_overlapping_hidden_route_does_not_match(#[case] reverse_rules: bool) {
        let selector = overlapping_selector(reverse_rules);

        assert!(!selector.filter_top_level_address("https://storage.example"));
        assert!(!selector.filter_route("https://storage.example/**"));
    }
}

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

use std::{collections::HashSet, sync::Arc};

use regex_automata::{
    dfa::{dense, Automaton, OverlappingState},
    util::syntax,
    Input, MatchKind,
};
use snafu::{IntoError, Location, Snafu};
use tracing::info;

use super::error::{Error, FilterSnafu};
use crate::{
    backend::metadata::{ContentAtResourceAddress, ResourceLocation, DEFAULT_NAMESPACE_NAME},
    common::{
        endpoint::EndpointUrl,
        routing::{az_blob_any_uri_regex, az_blob_object_uri_regex, s3_any_uri_regex, s3_object_uri_regex},
    },
};

/// Namespaces of a metadata backend that skip the namespace permission check.
pub type ExemptNamespaces = Arc<HashSet<String>>;

#[derive(Debug, Snafu)]
#[snafu(visibility(pub), module, context(suffix(false)))]
pub enum BuildError {
    #[snafu(display("failed to create the metadata namespace permission filter"))]
    DfaCreate {
        source: Box<dyn std::error::Error + Send + Sync>,
        #[snafu(provide, implicit)]
        location: Location,
    },
}

/// Whether a metadata request requires a namespace permission check.
#[derive(Debug, PartialEq)]
pub enum NamespaceValidation<'a> {
    /// The permission on the resolved namespace must be validated.
    Required(&'a str),
    /// The namespace is exempt from the permission check.
    Exempt,
}

/// Selects the metadata requests that require a namespace permission check.
///
/// Every request requires the check unless it is exempt. The lookup mirrors the metadata router: it
/// holds the routes of every storage endpoint bound to a metadata backend, in the router's order. A
/// request is exempt only when the route the router selects belongs to a metadata backend that does
/// not enable namespace permissions, or that exempts the requested namespace.
#[derive(Debug)]
pub struct NamespacePermissionFilter {
    lookup: dense::DFA<Vec<u32>>,
    lookup_rules: Vec<LookupRule>,
}

impl NamespacePermissionFilter {
    /// Build a filter from the metadata routes of storage endpoints, in the order the metadata router
    /// is built from. Each route carries the exempt namespaces of its metadata backend, or `None`
    /// when the backend does not enable namespace permissions.
    ///
    /// Return `None` when no route requires namespace permission checks.
    pub fn try_from_routes(
        az_blob_routes: impl IntoIterator<Item = (impl AsRef<EndpointUrl>, Option<ExemptNamespaces>)>,
        s3_routes: impl IntoIterator<Item = (impl AsRef<EndpointUrl>, Option<ExemptNamespaces>)>,
    ) -> Result<Option<Self>, BuildError> {
        let az_blob_patterns = az_blob_routes.into_iter().map(|(endpoint, exempt_namespaces)| {
            let endpoint = endpoint.as_ref();

            (
                az_blob_any_uri_regex(endpoint.scheme(), endpoint.hostname_port()),
                az_blob_object_uri_regex(endpoint.scheme(), endpoint.hostname_port()),
                exempt_namespaces,
            )
        });
        let s3_patterns = s3_routes.into_iter().map(|(endpoint, exempt_namespaces)| {
            let endpoint = endpoint.as_ref();

            (
                s3_any_uri_regex(endpoint.scheme(), endpoint.hostname_port(), endpoint.path()),
                s3_object_uri_regex(endpoint.scheme(), endpoint.hostname_port(), endpoint.path()),
                exempt_namespaces,
            )
        });

        let mut patterns = Vec::new();
        let mut lookup_rules = Vec::new();
        for (any_pattern, object_pattern, exempt_namespaces) in az_blob_patterns.chain(s3_patterns) {
            patterns.extend([any_pattern, object_pattern]);
            lookup_rules.extend([
                LookupRule {
                    kind: LookupRuleKind::FolderOrObject,
                    exempt_namespaces: exempt_namespaces.clone(),
                },
                LookupRule {
                    kind: LookupRuleKind::Object,
                    exempt_namespaces,
                },
            ]);
        }

        if lookup_rules.iter().all(|rule| rule.exempt_namespaces.is_none()) {
            return Ok(None);
        }

        let lookup = dense::Builder::new()
            .configure(dense::Config::new().minimize(true).match_kind(MatchKind::All))
            .syntax(syntax::Config::new().unicode(false))
            .build_many(&patterns)
            .map_err(|source| build_error::DfaCreate.into_error(Box::new(source)))?;
        info!(
            memory_usage = lookup.memory_usage(),
            "metadata namespace permission filter created"
        );

        Ok(Some(Self { lookup, lookup_rules }))
    }

    /// Return whether a metadata request requires a namespace permission check. An absent namespace
    /// resolves to the default namespace.
    pub fn get_namespace_validation<'a>(
        &self,
        resource_location: &ResourceLocation,
        namespace: Option<&'a str>,
    ) -> Result<NamespaceValidation<'a>, Error> {
        match resource_location {
            ResourceLocation::ResourceAddress(uri, _)
            | ResourceLocation::ResourceIdentity(uri)
            | ResourceLocation::ContentAtResourceAddress(
                ContentAtResourceAddress {
                    resource_address: uri, ..
                },
                _,
            ) => self.get_uri_namespace_validation(uri, namespace, |kind| matches!(kind, LookupRuleKind::Object)),
            ResourceLocation::FolderAddress(uri, _) => self.get_uri_namespace_validation(uri, namespace, |_| true),
        }
    }

    fn get_uri_namespace_validation<'a>(
        &self,
        uri: &str,
        namespace: Option<&'a str>,
        is_rule_matched: impl Fn(LookupRuleKind) -> bool,
    ) -> Result<NamespaceValidation<'a>, Error> {
        let namespace = namespace.unwrap_or(DEFAULT_NAMESPACE_NAME);
        let input = Input::new(uri);
        let mut state = OverlappingState::start();
        loop {
            self.lookup
                .try_search_overlapping_fwd(&input, &mut state)
                .map_err(|source| FilterSnafu.into_error(Box::new(source)))?;

            let Some(matched) = state.get_match() else {
                return Ok(NamespaceValidation::Required(namespace));
            };

            let rule = &self.lookup_rules[matched.pattern().as_usize()];
            if is_rule_matched(rule.kind) {
                let is_exempt = rule
                    .exempt_namespaces
                    .as_ref()
                    .is_none_or(|exempt_namespaces| exempt_namespaces.contains(namespace));

                return Ok(if is_exempt {
                    NamespaceValidation::Exempt
                } else {
                    NamespaceValidation::Required(namespace)
                });
            }
        }
    }
}

#[derive(Debug)]
struct LookupRule {
    kind: LookupRuleKind,
    exempt_namespaces: Option<ExemptNamespaces>,
}

#[derive(Debug, Clone, Copy)]
enum LookupRuleKind {
    Object,
    FolderOrObject,
}

#[cfg(test)]
mod tests {
    use std::{collections::HashSet, sync::Arc};

    use rstest::{fixture, rstest};

    use super::{
        ExemptNamespaces, NamespacePermissionFilter,
        NamespaceValidation::{self, Exempt, Required},
    };
    use crate::{backend::metadata::ResourceLocation, common::endpoint::EndpointUrl};

    #[fixture]
    fn configured_filter() -> NamespacePermissionFilter {
        NamespacePermissionFilter::try_from_routes(
            [
                (
                    EndpointUrl::parse_azure_blob_endpoint_url("https://account.blob.core.windows.net").unwrap(),
                    Some(exempt(["public"])),
                ),
                (
                    EndpointUrl::parse_azure_blob_endpoint_url("https://unchecked.blob.core.windows.net").unwrap(),
                    None,
                ),
            ],
            [
                (
                    EndpointUrl::parse_s3_endpoint_url("https://storage.example/bucket").unwrap(),
                    Some(exempt([])),
                ),
                (
                    EndpointUrl::parse_s3_endpoint_url("https://root.example").unwrap(),
                    Some(exempt([])),
                ),
            ],
        )
        .unwrap()
        .unwrap()
    }

    #[test]
    fn test_routes_without_namespace_permissions_create_no_filter() {
        let filter = NamespacePermissionFilter::try_from_routes(
            [(
                EndpointUrl::parse_azure_blob_endpoint_url("https://account.blob.core.windows.net").unwrap(),
                None,
            )],
            Vec::<(EndpointUrl, _)>::new(),
        )
        .unwrap();

        assert!(filter.is_none());
    }

    #[rstest]
    #[case(
        object("https://account.blob.core.windows.net/container/object"),
        None,
        Required("default")
    )]
    #[case(
        object("HTTPS://ACCOUNT.BLOB.CORE.WINDOWS.NET/container%2Fobject"),
        Some("ns"),
        Required("ns")
    )]
    #[case(
        object("https://account.blob.core.windows.net/container/object"),
        Some("public"),
        Exempt
    )]
    #[case(
        folder("https://account.blob.core.windows.net/container/"),
        Some("ns"),
        Required("ns")
    )]
    #[case(
        folder("https://account.blob.core.windows.net/container"),
        Some("ns"),
        Required("ns")
    )]
    #[case(
        folder("https://account.blob.core.windows.net/container?x=1"),
        Some("ns"),
        Required("ns")
    )]
    #[case(
        object("https://unchecked.blob.core.windows.net/container/object"),
        Some("ns"),
        Exempt
    )]
    #[case(folder("https://unchecked.blob.core.windows.net/container"), Some("ns"), Exempt)]
    #[case(object("https://storage.example/bucket/object"), Some("public"), Required("public"))]
    #[case(
        object("https://account.blob.core.windows.net/container/object?versionId=v1"),
        Some("ns"),
        Required("ns")
    )]
    #[case(
        object("https://storage.example/bucket/object?versionId=v1"),
        Some("ns"),
        Required("ns")
    )]
    #[case(object("https://storage.example/bucket/object?etag=e1"), Some("ns"), Required("ns"))]
    #[case(object("https://Storage.Example/bucket%2fobject"), None, Required("default"))]
    #[case(object("https://root.example/object"), Some("ns"), Required("ns"))]
    #[case(folder("https://root.example"), Some("ns"), Required("ns"))]
    fn test_get_namespace_validation(
        configured_filter: NamespacePermissionFilter,
        #[case] resource_location: ResourceLocation,
        #[case] namespace: Option<&str>,
        #[case] expected: NamespaceValidation<'_>,
    ) {
        assert_eq!(
            configured_filter
                .get_namespace_validation(&resource_location, namespace)
                .unwrap(),
            expected
        );
    }

    #[rstest]
    #[case(
        object("https://account.blob.core.windows.net/container"),
        Some("ns"),
        Required("ns")
    )]
    #[case(object("https://storage.example/other/object"), Some("ns"), Required("ns"))]
    #[case(
        object("https://other.blob.core.windows.net/container/object"),
        None,
        Required("default")
    )]
    #[case(object("https://root.example"), Some("ns"), Required("ns"))]
    #[case(object("https://root.example?x=1"), Some("ns"), Required("ns"))]
    #[case(object("https://root.example#f"), Some("ns"), Required("ns"))]
    #[case(folder("https://root.example?x=1"), Some("ns"), Required("ns"))]
    #[case(folder("https://root.example#f"), Some("ns"), Required("ns"))]
    #[case(
        folder("https://other.blob.core.windows.net/container"),
        Some("public"),
        Required("public")
    )]
    fn test_get_namespace_validation_route_miss_requires_validation(
        configured_filter: NamespacePermissionFilter,
        #[case] resource_location: ResourceLocation,
        #[case] namespace: Option<&str>,
        #[case] expected: NamespaceValidation<'_>,
    ) {
        assert_eq!(
            configured_filter
                .get_namespace_validation(&resource_location, namespace)
                .unwrap(),
            expected
        );
    }

    #[rstest]
    #[case(None, None, "a", Exempt)]
    #[case(None, Some(exempt([])), "a", Exempt)]
    #[case(Some(exempt([])), None, "a", Required("a"))]
    #[case(Some(exempt(["a"])), Some(exempt(["b"])), "a", Exempt)]
    #[case(Some(exempt(["a"])), Some(exempt(["b"])), "b", Required("b"))]
    fn test_get_namespace_validation_follows_route_selected_by_router(
        #[case] root_exempt_namespaces: Option<ExemptNamespaces>,
        #[case] bucket_exempt_namespaces: Option<ExemptNamespaces>,
        #[case] namespace: &str,
        #[case] expected: NamespaceValidation<'_>,
    ) {
        let filter = NamespacePermissionFilter::try_from_routes(
            Vec::<(EndpointUrl, _)>::new(),
            [
                (
                    EndpointUrl::parse_s3_endpoint_url("https://storage.example").unwrap(),
                    root_exempt_namespaces,
                ),
                (
                    EndpointUrl::parse_s3_endpoint_url("https://storage.example/bucket").unwrap(),
                    bucket_exempt_namespaces,
                ),
            ],
        )
        .unwrap();

        let namespace_validation = filter.map_or(Exempt, |filter| {
            filter
                .get_namespace_validation(&object("https://storage.example/bucket/object"), Some(namespace))
                .unwrap()
        });

        assert_eq!(namespace_validation, expected);
    }

    fn exempt<const N: usize>(namespaces: [&str; N]) -> ExemptNamespaces {
        Arc::new(HashSet::from(namespaces.map(String::from)))
    }

    fn object(uri: &str) -> ResourceLocation {
        ResourceLocation::ResourceAddress(uri.into(), None)
    }

    fn folder(uri: &str) -> ResourceLocation {
        ResourceLocation::FolderAddress(uri.into(), None)
    }
}

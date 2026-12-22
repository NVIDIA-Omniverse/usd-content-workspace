// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use tracing::instrument;

use crate::{
    azure::service::Storage,
    traits::capabilities::v1alpha::{
        route::RouteType, Capabilities as CapabilitiesV1Alpha, ListRoutesRequest, ListRoutesResponse,
        ListTopLevelAddressesRequest, ListTopLevelAddressesResponse, Route, TopLevelAddressEntry,
    },
    traits::{Request, Result},
};

use storage_core_util::additional_headers::AdditionalHeaders;

#[tonic::async_trait]
impl CapabilitiesV1Alpha for Storage {
    fn inner(&self) -> Option<&dyn CapabilitiesV1Alpha> {
        None
    }

    #[instrument(name = "azure::list_top_level_addresses", skip_all)]
    async fn list_top_level_addresses(
        &self,
        mut request: Request<ListTopLevelAddressesRequest>,
    ) -> Result<ListTopLevelAddressesResponse> {
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();

        let addresses = self.list_top_level_addresses_internal(additional_headers).await?;

        Ok(ListTopLevelAddressesResponse {
            items: addresses
                .into_iter()
                .map(|address| TopLevelAddressEntry {
                    top_level_address: address,
                })
                .collect(),
        })
    }

    #[instrument(name = "azure::list_routes", skip_all)]
    async fn list_routes(&self, mut request: Request<ListRoutesRequest>) -> Result<ListRoutesResponse> {
        let additional_headers = request.extensions_mut().remove::<AdditionalHeaders>();

        Ok(ListRoutesResponse {
            items: self
                .route_patterns_internal(additional_headers)
                .await?
                .into_iter()
                .map(|pattern| Route {
                    route_type: Some(RouteType::WildcardPattern(pattern)),
                })
                .collect(),
        })
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;

    use super::*;
    use crate::azure::secrets::{ClientCredentials, RoutesGranularity, Secrets};
    use crate::azure::service::Config;

    const AZURE_WILDCARD: &str = "https://*.blob.core.windows.net/**";
    const CONFIGURED_HOST: &str = "configured.blob.core.windows.net";

    fn route_patterns(response: ListRoutesResponse) -> Vec<String> {
        response
            .items
            .into_iter()
            .filter_map(|route| match route.route_type {
                Some(RouteType::WildcardPattern(pattern)) => Some(pattern),
                _ => None,
            })
            .collect()
    }

    fn storage_with(allow_unconfigured_endpoints: bool) -> Storage {
        Storage::new(
            Config {
                allow_unconfigured_endpoints,
                ..Config::default()
            },
            None,
        )
        .expect("storage construction should succeed")
    }

    /// Default (permissive) config advertises the broad wildcard route — this is
    /// the invariant the integration `routes` test relies on.
    #[tokio::test]
    async fn list_routes_advertises_wildcard_when_unconfigured_allowed() {
        let storage = storage_with(true);

        let patterns = route_patterns(
            storage
                .list_routes(Request::new(ListRoutesRequest {}))
                .await
                .expect("list_routes"),
        );

        assert!(patterns.iter().any(|p| p == AZURE_WILDCARD));
    }

    /// Strict mode drops the wildcard so clients can't discover unconfigured
    /// accounts.
    #[tokio::test]
    async fn list_routes_omits_wildcard_in_strict_mode() {
        let storage = storage_with(false);

        let patterns = route_patterns(
            storage
                .list_routes(Request::new(ListRoutesRequest {}))
                .await
                .expect("list_routes"),
        );

        assert!(!patterns.iter().any(|p| p == AZURE_WILDCARD));
    }

    /// A configured account with account routes granularity is advertised with a single route
    /// covering the whole account, without listing its containers, in both endpoint modes.
    #[tokio::test]
    async fn list_routes_advertises_configured_account_with_account_granularity() {
        for allow_unconfigured_endpoints in [true, false] {
            let secrets = Secrets(HashMap::from([(
                format!("https://{CONFIGURED_HOST}"),
                ClientCredentials {
                    routes_granularity: RoutesGranularity::Account,
                    ..Default::default()
                },
            )]));
            let storage = Storage::new(
                Config {
                    allow_unconfigured_endpoints,
                    ..Config::default()
                },
                Some(secrets),
            )
            .expect("storage construction should succeed");

            let patterns = route_patterns(
                storage
                    .list_routes(Request::new(ListRoutesRequest {}))
                    .await
                    .expect("list_routes"),
            );

            let mut expected = vec![format!("https://{CONFIGURED_HOST}/**")];
            expected.extend(allow_unconfigured_endpoints.then(|| AZURE_WILDCARD.to_string()));
            assert_eq!(patterns, expected);
        }
    }
}

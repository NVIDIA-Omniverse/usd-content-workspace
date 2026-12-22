// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use tracing::instrument;

use crate::{
    azure::service::Storage,
    traits::capabilities::v1beta::{
        route::RouteType, Capabilities, ListRoutesRequest, ListRoutesResponse, ListTopLevelAddressesRequest,
        ListTopLevelAddressesResponse, Route, TopLevelAddressEntry,
    },
    traits::{Request, Result},
};

use storage_core_util::additional_headers::AdditionalHeaders;

#[tonic::async_trait]
impl Capabilities for Storage {
    fn inner(&self) -> Option<&dyn Capabilities> {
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
    use super::*;
    use crate::azure::service::Config;
    use crate::traits::capabilities::v1alpha;

    const AZURE_WILDCARD: &str = "https://*.blob.core.windows.net/**";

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

    /// v1beta advertises exactly the routes v1alpha advertises, in both endpoint modes.
    #[tokio::test]
    async fn list_routes_matches_v1alpha() {
        for allow_unconfigured_endpoints in [true, false] {
            let storage = storage_with(allow_unconfigured_endpoints);

            let v1beta_patterns: Vec<String> = Capabilities::list_routes(&storage, Request::new(ListRoutesRequest {}))
                .await
                .expect("v1beta list_routes")
                .items
                .into_iter()
                .filter_map(|route| route.route_type.map(|RouteType::WildcardPattern(pattern)| pattern))
                .collect();
            let v1alpha_patterns: Vec<String> =
                v1alpha::Capabilities::list_routes(&storage, Request::new(v1alpha::ListRoutesRequest {}))
                    .await
                    .expect("v1alpha list_routes")
                    .items
                    .into_iter()
                    .filter_map(|route| {
                        route
                            .route_type
                            .map(|v1alpha::route::RouteType::WildcardPattern(pattern)| pattern)
                    })
                    .collect();

            assert_eq!(v1beta_patterns, v1alpha_patterns);
            assert_eq!(
                v1beta_patterns.iter().any(|p| p == AZURE_WILDCARD),
                allow_unconfigured_endpoints
            );
        }
    }
}

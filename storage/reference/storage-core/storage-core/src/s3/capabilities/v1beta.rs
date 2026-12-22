// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use tracing::instrument;

use crate::{
    traits::capabilities::v1beta::{
        route::RouteType, Capabilities, ListRoutesRequest, ListRoutesResponse, ListTopLevelAddressesRequest,
        ListTopLevelAddressesResponse, Route, TopLevelAddressEntry,
    },
    traits::{async_trait, Request, Result},
};

use super::super::service::Storage;

#[async_trait]
impl Capabilities for Storage {
    fn inner(&self) -> Option<&dyn Capabilities> {
        None
    }

    #[instrument(name = "s3::list_top_level_addresses", skip_all)]
    async fn list_top_level_addresses(
        &self,
        _request: Request<ListTopLevelAddressesRequest>,
    ) -> Result<ListTopLevelAddressesResponse> {
        // Gather any configured hosts from the config and return them as top level addresses.
        Ok(ListTopLevelAddressesResponse {
            items: self
                .secrets
                .read()
                .await
                .as_ref()
                .map(|object| {
                    object
                        .keys()
                        .map(|key| TopLevelAddressEntry {
                            top_level_address: key.to_string(),
                        })
                        .collect::<Vec<_>>()
                })
                .unwrap_or_default(),
        })
    }

    #[instrument(name = "s3::list_routes", skip_all)]
    async fn list_routes(&self, _request: Request<ListRoutesRequest>) -> Result<ListRoutesResponse> {
        Ok(ListRoutesResponse {
            items: self
                .route_patterns_internal()
                .await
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
    use crate::s3::secrets::{ClientCredentials, Secrets};
    use crate::s3::service::Config;
    use crate::traits::capabilities::v1alpha;

    const CONFIGURED_HOST: &str = "configured.s3.us-east-1.amazonaws.com";

    fn storage_with(allow_unconfigured_endpoints: bool) -> Storage {
        let secrets = Secrets(HashMap::from([(
            format!("https://{CONFIGURED_HOST}"),
            ClientCredentials {
                access_key_id: Some("abc".to_string()),
                secret_access_key: Some("xyz".to_string()),
                ..Default::default()
            },
        )]));
        Storage::new(
            Config {
                allow_unconfigured_endpoints,
                ..Config::default()
            },
            Some(secrets),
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
            assert!(v1beta_patterns.iter().any(|p| p.contains(CONFIGURED_HOST)));
        }
    }
}

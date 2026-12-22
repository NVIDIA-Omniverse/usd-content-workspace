// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

pub mod v1alpha;
pub mod v1beta;

use futures::StreamExt;
use tracing::{info_span, instrument, Instrument};
use url::{Position, Url};

use crate::azure::error::{Error, SdkError};
use crate::azure::secrets::RoutesGranularity;
use crate::azure::service::Storage;
use storage_core_builder::traits::error::Result;
use storage_core_util::additional_headers::{AdditionalHeaders, RequestType};

impl Storage {
    /// The route wildcard patterns this backend serves, shared by every capabilities API version.
    #[instrument(name = "azure::route_patterns_internal", skip_all)]
    pub(crate) async fn route_patterns_internal(
        &self,
        additional_headers: Option<AdditionalHeaders>,
    ) -> Result<Vec<String>> {
        // Always advertise routes for every configured storage account so that clients can reach
        // them regardless of the allow_unconfigured_endpoints setting: a single route for the
        // whole account, or a route for each of its containers, as the account's configured
        // routes granularity says.
        let mut routes = Vec::new();
        for (account_url, routes_granularity) in self.configured_accounts_internal().await? {
            match routes_granularity {
                RoutesGranularity::Account => {
                    debug_assert_eq!(account_url.path(), "/");
                    debug_assert!(account_url.query().is_none());
                    debug_assert!(account_url.fragment().is_none());

                    routes.push(format!("{}/**", &account_url[..Position::BeforePath]));
                },
                RoutesGranularity::Container => {
                    let container_routes = self
                        .list_containers_internal(
                            &account_url,
                            additional_headers.as_ref(),
                            |account_url, container_name| {
                                debug_assert_eq!(account_url.path(), "/");
                                debug_assert!(account_url.query().is_none());
                                debug_assert!(account_url.fragment().is_none());

                                format!("{}/{container_name}/**", &account_url[..Position::BeforePath])
                            },
                        )
                        .await?;
                    routes.extend(container_routes);
                },
            }
        }

        // When unconfigured endpoints are allowed, also advertise the broad wildcard that covers
        // all Azure Blob Storage accounts.  When blocked, omit it so clients only discover the
        // explicitly configured storage account routes.
        let maybe_wildcard = self
            .config
            .allow_unconfigured_endpoints
            .then(|| "https://*.blob.core.windows.net/**".to_string());
        routes.extend(maybe_wildcard);

        Ok(routes)
    }

    #[instrument(name = "azure::list_top_level_addresses_internal", skip_all)]
    pub async fn list_top_level_addresses_internal(
        &self,
        additional_headers: Option<AdditionalHeaders>,
    ) -> Result<Vec<String>> {
        // Top Level Addresses should be able to be passed to list/list_stat, so for azure we need
        // to actually get the containers from each storage account.
        let mut addresses = Vec::new();
        for (account_url, _) in self.configured_accounts_internal().await? {
            let container_addresses = self
                .list_containers_internal(
                    &account_url,
                    additional_headers.as_ref(),
                    |account_url, container_name| {
                        debug_assert_eq!(account_url.path(), "/");
                        debug_assert!(account_url.query().is_none());
                        debug_assert!(account_url.fragment().is_none());

                        format!("{}/{container_name}", &account_url[..Position::BeforePath])
                    },
                )
                .await?;
            addresses.extend(container_addresses);
        }

        Ok(addresses)
    }

    /// The url and the routes granularity of every storage account configured in the secrets.
    async fn configured_accounts_internal(&self) -> Result<Vec<(Url, RoutesGranularity)>> {
        let accounts = self
            .secrets
            .read()
            .await
            .as_ref()
            .map(|secrets| {
                secrets
                    .iter()
                    .map(|(url, credentials)| (url.clone(), credentials.routes_granularity))
                    .collect::<Vec<_>>()
            })
            .unwrap_or_default();

        let mut parsed = Vec::with_capacity(accounts.len());
        for (url, routes_granularity) in accounts {
            parsed.push((Url::parse(&url).map_err(Error::from)?, routes_granularity));
        }

        Ok(parsed)
    }

    /// Lists the containers of the storage account at `account_url`, mapping each one with `map`,
    /// which receives the storage account url and the container name.
    #[instrument(name = "azure::list_containers_internal", skip_all)]
    async fn list_containers_internal<T>(
        &self,
        account_url: &Url,
        additional_headers: Option<&AdditionalHeaders>,
        map: impl Fn(&Url, &str) -> T,
    ) -> Result<Vec<T>> {
        let client = self.client_from_url(account_url).await?;
        let mut builder = client.list_containers();
        if let Some(additional_headers) = additional_headers.cloned() {
            builder = builder.context(Self::create_custom_context(additional_headers, RequestType::Api)?);
        }

        let mut stream = builder.into_stream();

        let mut items = Vec::new();
        while let Some(page) = stream.next().instrument(info_span!("List Containers")).await {
            let results = page.map_err(SdkError::from).map_err(Error::from)?;
            items.extend(
                results
                    .containers
                    .iter()
                    .map(|container| map(account_url, &container.name)),
            );
        }

        Ok(items)
    }
}

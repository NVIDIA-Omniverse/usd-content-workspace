// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use storage_core::traits::versioning::v1beta2::{EnumerateVersionsRequest, EnumerateVersionsResponse, VersionsOrder};
use storage_core_builder::api_services::versioning::v1beta2::rest::EnumerateVersionsResponse as RestEnumerateVersionsResponse;
use tokio::sync::mpsc;
use tokio_stream::wrappers::ReceiverStream;
use tonic::Status;
use urlencoding::encode;

use super::VersioningRestClient;
use crate::clients::traits::v1beta2::VersioningV1Beta2;
use crate::headers::HeadersConfig;

pub struct VersioningClient {
    client: VersioningRestClient,
}

impl VersioningClient {
    pub fn new(port: u16, headers_config: HeadersConfig) -> Self {
        Self {
            client: VersioningRestClient::new(port, headers_config),
        }
    }
}

#[tonic::async_trait]
impl VersioningV1Beta2 for VersioningClient {
    async fn enumerate_versions(
        &mut self,
        request: EnumerateVersionsRequest,
    ) -> Result<ReceiverStream<Result<EnumerateVersionsResponse, Status>>, Status> {
        let path = format!("v1beta2/versioning/{}/versions", encode(&request.resource_address));
        let (tx, rx) = mpsc::channel(1);
        let mut client = self.client.clone();
        tokio::spawn(async move {
            let mut continuation_handle: Option<String> = None;
            loop {
                let body = match client.enumerate_versions(&path, continuation_handle.as_deref()).await {
                    Ok(body) => body,
                    Err(e) => {
                        let _ = tx.send(Err(e)).await;
                        return;
                    },
                };
                let page: RestEnumerateVersionsResponse = serde_json::from_slice(&body).unwrap();
                let _ = tx
                    .send(Ok(EnumerateVersionsResponse {
                        items: page.items,
                        versions_order: VersionsOrder::from_str_name(&page.versions_order)
                            .unwrap_or(VersionsOrder::Unspecified)
                            .into(),
                    }))
                    .await;
                match page.next_continuation_handle {
                    Some(handle) => continuation_handle = Some(handle),
                    None => break,
                }
            }
        });
        Ok(ReceiverStream::new(rx))
    }
}

// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use storage_core::traits::filefolder::v1beta2::{
    file_folder_service_client::FileFolderServiceClient, CreateFolderRequest, CreateFolderResponse,
    GetFolderModeRequest, GetFolderModeResponse, ListItem, ListStatRequest,
};
use tonic::transport::Channel;
use tonic::Status;

use super::super::{connect_with_retries, request_with_headers_config};
use crate::clients::traits::v1beta2::FileFolderV1Beta2;
use crate::headers::HeadersConfig;

pub struct FileFolderClient {
    client: FileFolderServiceClient<Channel>,
    headers_config: HeadersConfig,
}

impl FileFolderClient {
    pub async fn new(address: impl AsRef<str>, headers_config: HeadersConfig) -> Self {
        let client = connect_with_retries(|| FileFolderServiceClient::connect(address.as_ref().to_owned())).await;
        Self { client, headers_config }
    }
}

#[tonic::async_trait]
impl FileFolderV1Beta2 for FileFolderClient {
    async fn list_stat(&mut self, request: ListStatRequest) -> Result<Vec<ListItem>, Status> {
        let mut stream = self
            .client
            .list_stat(request_with_headers_config(request, &self.headers_config))
            .await?
            .into_inner();
        let mut entries = Vec::new();
        while let Some(page) = stream.message().await? {
            entries.extend(page.entries);
        }
        Ok(entries)
    }

    async fn create_folder(&mut self, request: CreateFolderRequest) -> Result<CreateFolderResponse, Status> {
        Ok(self
            .client
            .create_folder(request_with_headers_config(request, &self.headers_config))
            .await?
            .into_inner())
    }

    async fn get_folder_mode(&mut self, request: GetFolderModeRequest) -> Result<GetFolderModeResponse, Status> {
        Ok(self
            .client
            .get_folder_mode(request_with_headers_config(request, &self.headers_config))
            .await?
            .into_inner())
    }
}

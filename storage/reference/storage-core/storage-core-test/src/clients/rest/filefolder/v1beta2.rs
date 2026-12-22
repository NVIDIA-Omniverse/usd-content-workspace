// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use storage_core::traits::filefolder::v1beta2::{
    CreateFolderRequest, CreateFolderResponse, FolderAddress, GetFolderModeRequest, GetFolderModeResponse, ListItem,
    ListRequest, ListResponse, ListResponseWithContinueToken, ListStatRequest,
};
use storage_core::traits::fileobject::v1beta2::ResourceInfo;
use storage_core_builder::api_services::filefolder::v1beta2::rest::ListStatResponse;
use tonic::Status;
use urlencoding::encode;

use super::FileFolderRestClient;
use crate::clients::traits::v1beta2::FileFolderV1Beta2;
use crate::headers::HeadersConfig;

pub struct FileFolderClient {
    client: FileFolderRestClient,
}

impl FileFolderClient {
    pub fn new(port: u16, headers_config: HeadersConfig) -> Self {
        Self {
            client: FileFolderRestClient::new(port, headers_config),
        }
    }

    /// Lists one page of the request's folder: at most `max_page_size` entries, continuing from
    /// `continuation_handle`. The result carries the handle of the next page, if there is one.
    pub async fn list_page(
        &mut self,
        request: ListRequest,
        max_page_size: Option<u32>,
        continuation_handle: Option<String>,
    ) -> Result<ListResponseWithContinueToken, Status> {
        let folder = request
            .folder
            .ok_or_else(|| Status::invalid_argument("folder is required"))?;
        let path = format!("v1beta2/filefolder/{}/list", encode(&folder.uri));
        let body = self
            .client
            .list_page(&path, max_page_size, continuation_handle.as_deref())
            .await?;
        let page: storage_core_builder::api_services::filefolder::v1beta2::rest::ListResponse =
            serde_json::from_slice(&body).map_err(|e| Status::internal(format!("invalid List response: {e}")))?;
        Ok(ListResponseWithContinueToken {
            response: ListResponse {
                subfolder_addresses: page
                    .subfolder_addresses
                    .into_iter()
                    .map(|uri| FolderAddress { uri })
                    .collect(),
                sub_resource_addresses: page.sub_resource_addresses,
            },
            continue_token: page.next_continuation_handle,
        })
    }
}

#[tonic::async_trait]
impl FileFolderV1Beta2 for FileFolderClient {
    async fn list_stat(&mut self, request: ListStatRequest) -> Result<Vec<ListItem>, Status> {
        let folder = request
            .folder
            .ok_or_else(|| Status::invalid_argument("folder is required"))?;
        let path = format!("v1beta2/filefolder/{}/liststat", encode(&folder.uri));
        let mut entries = Vec::new();
        let mut continuation_handle: Option<String> = None;
        loop {
            let body = self.client.list_stat(&path, continuation_handle.as_deref()).await?;
            let page: ListStatResponse = serde_json::from_slice(&body).unwrap();
            entries.extend(page.entries.into_iter().map(|item| ListItem {
                resource_info: Some(ResourceInfo {
                    metadata: item.metadata,
                    // The REST entry's address is the file's plain address, as the gRPC ResourceInfo's is.
                    resource_address: item.resource_address.clone(),
                    etag: item.etag,
                    versioned_resource_address: item.versioned_resource_address,
                }),
                resource_address: item.resource_address,
            }));
            match page.next_continuation_handle {
                Some(handle) => continuation_handle = Some(handle),
                None => break,
            }
        }
        Ok(entries)
    }

    async fn create_folder(&mut self, request: CreateFolderRequest) -> Result<CreateFolderResponse, Status> {
        let folder = request
            .folder
            .ok_or_else(|| Status::invalid_argument("folder is required"))?;
        self.client
            .create_folder(&format!("v1beta2/filefolder/{}", encode(&folder.uri)))
            .await?;
        Ok(CreateFolderResponse {})
    }

    async fn get_folder_mode(&mut self, request: GetFolderModeRequest) -> Result<GetFolderModeResponse, Status> {
        let folder = request
            .folder
            .ok_or_else(|| Status::invalid_argument("folder is required"))?;
        let body = self
            .client
            .get_folder_mode(&format!("v1beta2/filefolder/{}/folder-mode", encode(&folder.uri)))
            .await?;
        Ok(serde_json::from_slice(&body).unwrap())
    }
}

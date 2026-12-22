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

use crate::{
    access_log::context::AccessContext,
    backend::access_log::{utils::register_streamed_or_paginated_context, AccessLogService},
};
use futures::StreamExt;
use serde_json::json;
use storage_core::traits::{async_trait, filefolder::v1alpha::*, BoxStream, Request, Result, StreamingOptions};

#[async_trait]
impl<S: FileFolder> FileFolder for AccessLogService<S> {
    fn inner(&self) -> Option<&dyn FileFolder> {
        None
    }

    async fn list(
        &self,
        request: Request<ListRequest>,
        streaming: StreamingOptions,
    ) -> Result<BoxStream<ListResponseWithContinueToken>> {
        let context = register_streamed_or_paginated_context(
            request.extensions(),
            get_list_request_params(request.get_ref()),
            &streaming,
        );

        let result = self.inner.list(request, streaming).await;

        result.map(|stream| {
            stream
                .inspect(move |result| {
                    if let Ok(response) = result {
                        context.stage_unary(get_list_response_detail(&response.response));
                    }
                })
                .boxed()
        })
    }

    async fn list_stat(
        &self,
        request: Request<ListStatRequest>,
        streaming: StreamingOptions,
    ) -> Result<BoxStream<ListStatResponseWithContinueToken>> {
        let context = register_streamed_or_paginated_context(
            request.extensions(),
            get_list_stat_request_params(request.get_ref()),
            &streaming,
        );

        let result = self.inner.list_stat(request, streaming).await;

        result.map(|stream| {
            stream
                .inspect(move |result| {
                    if let Ok(response) = result {
                        context.stage_unary(get_list_stat_response_detail(&response.response));
                    }
                })
                .boxed()
        })
    }

    async fn delete_folder(&self, request: Request<DeleteFolderRequest>) -> Result<DeleteFolderResponse> {
        let context = AccessContext::register_unary(
            request.extensions(),
            get_delete_folder_request_params(request.get_ref()),
        );

        let result = self.inner.delete_folder(request).await;

        result.inspect(|response| context.stage_unary(get_delete_folder_response_detail(response)))
    }

    async fn create_folder(&self, request: Request<CreateFolderRequest>) -> Result<CreateFolderResponse> {
        let context = AccessContext::register_unary(
            request.extensions(),
            get_create_folder_request_params(request.get_ref()),
        );

        let result = self.inner.create_folder(request).await;

        result.inspect(|response| context.stage_unary(get_create_folder_response_detail(response)))
    }

    async fn get_folder_mode(&self, request: Request<GetFolderModeRequest>) -> Result<GetFolderModeResponse> {
        let context = AccessContext::register_unary(
            request.extensions(),
            get_get_folder_mode_request_params(request.get_ref()),
        );

        let result = self.inner.get_folder_mode(request).await;

        result.inspect(|response| context.stage_unary(get_get_folder_mode_response_detail(response)))
    }
}

fn get_list_request_params(message: &ListRequest) -> serde_json::Value {
    json!({
        "resource": get_folder_address_uri(&message.folder).unwrap_or_default(),
        "folder": get_folder_address_uri(&message.folder),
    })
}

fn get_list_response_detail(message: &ListResponse) -> serde_json::Value {
    json!({
        "subfolder_addresses_len": message.subfolder_addresses.len(),
        "sub_resource_addresses_len": message.sub_resource_addresses.len(),
    })
}

fn get_list_stat_request_params(message: &ListStatRequest) -> serde_json::Value {
    json!({
        "resource": get_folder_address_uri(&message.folder).unwrap_or_default(),
        "folder": get_folder_address_uri(&message.folder),
        "include_native_metadata": message.include_native_metadata,
    })
}

fn get_list_stat_response_detail(message: &ListStatResponse) -> serde_json::Value {
    json!({
        "subfolder_addresses_len": message.subfolder_addresses.len(),
        "entries_len": message.entries.len(),
    })
}

fn get_delete_folder_request_params(message: &DeleteFolderRequest) -> serde_json::Value {
    json!({
        "resource": get_folder_address_uri(&message.folder).unwrap_or_default(),
        "folder": get_folder_address_uri(&message.folder),
    })
}

fn get_delete_folder_response_detail(_message: &DeleteFolderResponse) -> serde_json::Value {
    json!({})
}

fn get_create_folder_request_params(message: &CreateFolderRequest) -> serde_json::Value {
    json!({
        "resource": get_folder_address_uri(&message.folder).unwrap_or_default(),
        "folder": get_folder_address_uri(&message.folder),
    })
}

fn get_create_folder_response_detail(_message: &CreateFolderResponse) -> serde_json::Value {
    json!({})
}

fn get_get_folder_mode_request_params(message: &GetFolderModeRequest) -> serde_json::Value {
    json!({
        "resource": get_folder_address_uri(&message.folder).unwrap_or_default(),
        "folder": get_folder_address_uri(&message.folder),
    })
}

fn get_get_folder_mode_response_detail(message: &GetFolderModeResponse) -> serde_json::Value {
    json!({
        "folder_mode": message.folder_mode,
    })
}

fn get_folder_address_uri(address: &Option<FolderAddress>) -> Option<&str> {
    address.as_ref().map(|folder| folder.uri.as_str())
}

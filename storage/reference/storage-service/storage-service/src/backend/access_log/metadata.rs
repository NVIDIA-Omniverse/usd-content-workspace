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

use crate::access_log::context::AccessContext;
use crate::backend::{
    access_log::{utils::register_streamed_or_paginated_context, AccessLogService},
    metadata::*,
};
use futures::StreamExt;
use serde_json::json;
use storage_core::traits::{async_trait, BoxStream, Request, Result, StreamingOptions};

#[async_trait]
impl<S: Metadata> Metadata for AccessLogService<S> {
    fn inner(&self) -> Option<&dyn Metadata> {
        None
    }

    async fn get_metadata_batch(&self, request: Request<GetMetadataBatchRequest>) -> Result<GetMetadataBatchResponse> {
        let context = AccessContext::register_batch(
            request.extensions(),
            request
                .get_ref()
                .requests
                .iter()
                .map(get_get_metadata_batch_request_entry_params),
        );

        self.inner.get_metadata_batch(request).await.inspect(|response| {
            context.stage_batch(response.results.iter().map(|entry| {
                (
                    entry.request_index as usize,
                    get_get_metadata_batch_response_entry_detail(entry),
                )
            }))
        })
    }

    async fn query_metadata(
        &self,
        request: Request<QueryMetadataRequest>,
        options: StreamingOptions,
    ) -> Result<BoxStream<QueryMetadataResponsePage>> {
        let context = register_streamed_or_paginated_context(
            request.extensions(),
            get_query_metadata_request_params(request.get_ref()),
            &options,
        );

        let result = self.inner.query_metadata(request, options).await;

        result.map(|stream| {
            stream
                .map(move |item| {
                    item.inspect(|page| {
                        context.stage_unary(get_query_metadata_response_detail(&page.response));
                    })
                })
                .boxed()
        })
    }

    async fn update_metadata_batch(
        &self,
        request: Request<UpdateMetadataBatchRequest>,
    ) -> Result<UpdateMetadataBatchResponse> {
        let context = AccessContext::register_batch(
            request.extensions(),
            request
                .get_ref()
                .requests
                .iter()
                .map(get_update_metadata_batch_request_entry_params),
        );

        self.inner.update_metadata_batch(request).await.inspect(|response| {
            context.stage_batch(response.results.iter().map(|entry| {
                (
                    entry.request_index as usize,
                    get_update_metadata_batch_response_entry_detail(entry),
                )
            }))
        })
    }

    async fn delete_metadata_batch(
        &self,
        request: Request<DeleteMetadataBatchRequest>,
    ) -> Result<DeleteMetadataBatchResponse> {
        let context = AccessContext::register_batch(
            request.extensions(),
            request
                .get_ref()
                .requests
                .iter()
                .map(get_delete_metadata_batch_request_entry_params),
        );

        self.inner.delete_metadata_batch(request).await.inspect(|response| {
            context.stage_batch(response.results.iter().map(|entry| {
                (
                    entry.request_index as usize,
                    get_delete_metadata_batch_response_entry_detail(entry),
                )
            }))
        })
    }
}

fn get_get_metadata_batch_request_entry_params(message: &GetMetadataBatchRequestEntry) -> serde_json::Value {
    json!({
        "resource": get_resource_location_uri(&message.resource_location),
        "resource_location": get_resource_location(&message.resource_location),
        "user_metadata_key": message.user_metadata_key,
        "namespace": message.namespace,
    })
}

fn get_get_metadata_batch_response_entry_detail(message: &GetMetadataBatchResponseEntry) -> serde_json::Value {
    use get_metadata_batch_response_entry::Outcome;

    json!({
        "outcome": match &message.outcome {
            Some(Outcome::Success(success)) => json!({ "success": { "etag": success.etag } }),
            Some(Outcome::Error(error)) => json!({ "error": get_batch_error_metadata(error) }),
            None => serde_json::Value::Null,
        },
    })
}

fn get_update_metadata_batch_request_entry_params(message: &UpdateMetadataBatchRequestEntry) -> serde_json::Value {
    json!({
        "resource": get_resource_location_uri(&message.resource_location),
        "resource_location": get_resource_location(&message.resource_location),
        "user_metadata_key": message.user_metadata_key,
        "expected_etag": message.expected_etag,
        "namespace": message.namespace,
    })
}

fn get_update_metadata_batch_response_entry_detail(message: &UpdateMetadataBatchResponseEntry) -> serde_json::Value {
    use update_metadata_batch_response_entry::Outcome;

    json!({
        "outcome": match &message.outcome {
            Some(Outcome::Success(success)) => json!({ "success": { "etag": success.etag } }),
            Some(Outcome::Error(error)) => json!({ "error": get_batch_error_metadata(error) }),
            None => serde_json::Value::Null,
        },
    })
}

fn get_delete_metadata_batch_request_entry_params(message: &DeleteMetadataBatchRequestEntry) -> serde_json::Value {
    json!({
        "resource": get_resource_location_uri(&message.resource_location),
        "resource_location": get_resource_location(&message.resource_location),
        "user_metadata_key": message.user_metadata_key,
        "expected_etag": message.expected_etag,
        "namespace": message.namespace,
    })
}

fn get_delete_metadata_batch_response_entry_detail(message: &DeleteMetadataBatchResponseEntry) -> serde_json::Value {
    use delete_metadata_batch_response_entry::Outcome;

    json!({
        "outcome": match &message.outcome {
            Some(Outcome::Success(_)) => json!({ "success": {} }),
            Some(Outcome::Error(error)) => json!({ "error": get_batch_error_metadata(error) }),
            None => serde_json::Value::Null,
        },
    })
}

fn get_query_metadata_request_params(message: &QueryMetadataRequest) -> serde_json::Value {
    json!({
        "resource": get_resource_location_uri(&message.resource_location),
        "resource_location": get_resource_location(&message.resource_location),
        "namespace": message.namespace,
    })
}

fn get_query_metadata_response_detail(message: &QueryMetadataResponse) -> serde_json::Value {
    json!({
        "results_len": message.results.len(),
    })
}

fn get_resource_location(location: &ResourceLocation) -> serde_json::Value {
    match location {
        ResourceLocation::ResourceAddress(address, _) => json!({ "resource_address": address }),
        ResourceLocation::ResourceIdentity(identity) => json!({ "resource_identity": identity }),
        ResourceLocation::FolderAddress(address, _) => json!({ "folder_address": address }),
        ResourceLocation::ContentAtResourceAddress(content, _) => json!({
            "content_at_resource_address": {
                "resource_address": content.resource_address,
                "resource_etag": content.resource_etag.as_str(),
            },
        }),
    }
}

fn get_resource_location_uri(location: &ResourceLocation) -> &str {
    match location {
        ResourceLocation::ResourceAddress(address, _) | ResourceLocation::FolderAddress(address, _) => address,
        ResourceLocation::ResourceIdentity(identity) => identity,
        ResourceLocation::ContentAtResourceAddress(content, _) => &content.resource_address,
    }
}

fn get_batch_error_metadata(message: &BatchErrorEntry) -> serde_json::Value {
    use batch_error_entry::Code;

    let code = match Code::try_from(message.code) {
        Ok(Code::InvalidArgument) => json!("invalid_argument"),
        Ok(Code::NotFound) => json!("not_found"),
        Ok(Code::PermissionDenied) => json!("permission_denied"),
        Ok(Code::FailedPrecondition) => json!("failed_precondition"),
        Ok(Code::Internal) => json!("internal"),
        Ok(Code::ResourceExhausted) => json!("resource_exhausted"),
        Ok(Code::Unavailable) => json!("unavailable"),
        Ok(Code::Unspecified) | Err(_) => json!(message.code),
    };

    json!({
        "code": code,
        "message": message.message,
    })
}

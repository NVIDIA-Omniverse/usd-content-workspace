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
use storage_core::traits::{async_trait, versioning::v1alpha::*, BoxStream, Request, Result, StreamingOptions};

#[async_trait]
impl<S: Versioning> Versioning for AccessLogService<S> {
    fn inner(&self) -> Option<&dyn Versioning> {
        None
    }

    async fn enumerate_versions(
        &self,
        request: Request<EnumerateVersionsRequest>,
        streaming: StreamingOptions,
        version_id_token: Option<String>,
    ) -> Result<BoxStream<EnumerateVersionsResponseWithContinueToken>> {
        let context = register_streamed_or_paginated_context(
            request.extensions(),
            get_enumerate_versions_request_params(request.get_ref()),
            &streaming,
        );

        let result = self
            .inner
            .enumerate_versions(request, streaming, version_id_token)
            .await;

        result.map(|stream| {
            stream
                .inspect(move |result| {
                    if let Ok(response) = result {
                        context.stage_unary(get_enumerate_versions_response_detail(&response.response));
                    }
                })
                .boxed()
        })
    }

    async fn is_versioned(&self, request: Request<IsVersionedRequest>) -> Result<IsVersionedResponse> {
        let context =
            AccessContext::register_unary(request.extensions(), get_is_versioned_request_params(request.get_ref()));

        let result = self.inner.is_versioned(request).await;

        result.inspect(|response| context.stage_unary(get_is_versioned_response_detail(response)))
    }
}

fn get_enumerate_versions_request_params(message: &EnumerateVersionsRequest) -> serde_json::Value {
    json!({
        "resource": message.resource_address,
        "resource_address": message.resource_address,
    })
}

fn get_enumerate_versions_response_detail(message: &EnumerateVersionsResponse) -> serde_json::Value {
    json!({
        "items_len": message.items.len(),
        "versions_order": get_versions_order_metadata(message.versions_order),
    })
}

fn get_is_versioned_request_params(message: &IsVersionedRequest) -> serde_json::Value {
    json!({
        "resource": message.resource_address,
        "resource_address": message.resource_address,
    })
}

fn get_is_versioned_response_detail(message: &IsVersionedResponse) -> serde_json::Value {
    json!({
        "is_versioned": message.is_versioned,
    })
}

fn get_versions_order_metadata(value: i32) -> serde_json::Value {
    match VersionsOrder::try_from(value) {
        Ok(VersionsOrder::NewestFirst) => json!("newest_first"),
        Ok(VersionsOrder::OldestFirst) => json!("oldest_first"),
        Ok(VersionsOrder::ByKey) => json!("by_key"),
        Ok(VersionsOrder::Unspecified) | Err(_) => json!(value),
    }
}

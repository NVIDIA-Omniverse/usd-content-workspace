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

use crate::{access_log::context::AccessContext, backend::access_log::AccessLogService};
use serde_json::json;
use storage_core::traits::{async_trait, capabilities::v1alpha::*, Request, Result};

#[async_trait]
impl<S: Capabilities> Capabilities for AccessLogService<S> {
    fn inner(&self) -> Option<&dyn Capabilities> {
        None
    }

    async fn list_top_level_addresses(
        &self,
        request: Request<ListTopLevelAddressesRequest>,
    ) -> Result<ListTopLevelAddressesResponse> {
        let context = AccessContext::register_unary(
            request.extensions(),
            get_list_top_level_addresses_request_params(request.get_ref()),
        );

        let result = self.inner.list_top_level_addresses(request).await;

        result.inspect(|response| context.stage_unary(get_list_top_level_addresses_response_detail(response)))
    }

    async fn list_routes(&self, request: Request<ListRoutesRequest>) -> Result<ListRoutesResponse> {
        let context =
            AccessContext::register_unary(request.extensions(), get_list_routes_request_params(request.get_ref()));

        let result = self.inner.list_routes(request).await;

        result.inspect(|response| context.stage_unary(get_list_routes_response_detail(response)))
    }
}

fn get_list_top_level_addresses_request_params(_message: &ListTopLevelAddressesRequest) -> serde_json::Value {
    json!({})
}

fn get_list_top_level_addresses_response_detail(message: &ListTopLevelAddressesResponse) -> serde_json::Value {
    json!({
        "items_len": message.items.len(),
    })
}

fn get_list_routes_request_params(_message: &ListRoutesRequest) -> serde_json::Value {
    json!({})
}

fn get_list_routes_response_detail(message: &ListRoutesResponse) -> serde_json::Value {
    json!({
        "items_len": message.items.len(),
    })
}

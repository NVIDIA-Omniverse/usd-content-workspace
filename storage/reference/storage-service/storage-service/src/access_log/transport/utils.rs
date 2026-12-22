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

use http::HeaderMap;

use super::{
    super::{
        context::AccessContext,
        types::{AccessLogEmitter, Transport},
    },
    operations::Operation,
};
use crate::config::AccessLogConfig;

pub struct CompletionGuard {
    pub context: Option<AccessContext>,
    cancelled_status: u32,
}

impl CompletionGuard {
    pub fn new(context: AccessContext, cancelled_status: u32) -> Self {
        Self {
            context: Some(context),
            cancelled_status,
        }
    }
}

impl Drop for CompletionGuard {
    fn drop(&mut self) {
        if let Some(context) = &self.context {
            context.finish(self.cancelled_status);
        }
    }
}

pub fn create_context(
    config: &AccessLogConfig,
    transport: Transport,
    endpoint: String,
    operation: Option<Operation>,
    headers: &HeaderMap,
    emitter: AccessLogEmitter,
) -> AccessContext {
    let captured = config
        .headers
        .iter()
        .filter_map(|(property, name)| {
            headers
                .get(name.as_header_name())
                .map(|value| (property.clone(), String::from_utf8_lossy(value.as_bytes()).into_owned()))
        })
        .collect();

    AccessContext::new(transport, endpoint, operation, captured, emitter)
}

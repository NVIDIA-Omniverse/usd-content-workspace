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

use serde_json::{json, Value};
use storage_core::traits::StreamingOptions;
use storage_core_protos::google::protobuf::Timestamp;
use time::{macros::format_description, OffsetDateTime};

use crate::access_log::context::AccessContext;

pub fn register_streamed_or_paginated_context(
    extensions: &http::Extensions,
    params: Value,
    options: &StreamingOptions,
) -> AccessContext {
    match options {
        StreamingOptions::Paginated(_) => AccessContext::register_unary(extensions, params),
        StreamingOptions::Streamed => AccessContext::register_streaming(extensions, params),
    }
}

pub fn get_timestamp_metadata(message: &Timestamp) -> Value {
    let formatted = OffsetDateTime::from_unix_timestamp_nanos(
        i128::from(message.seconds) * 1_000_000_000 + i128::from(message.nanos),
    )
    .ok()
    .and_then(|timestamp| {
        timestamp
            .format(format_description!(
                "[year]-[month]-[day]T[hour]:[minute]:[second].[subsecond digits:9]Z"
            ))
            .ok()
    });

    match formatted {
        Some(timestamp) => Value::String(timestamp),
        None => json!({
            "seconds": message.seconds,
            "nanos": message.nanos,
        }),
    }
}

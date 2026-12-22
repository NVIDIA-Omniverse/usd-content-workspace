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

//! W3C trace context (`traceparent`) helpers.

use http::HeaderName;

pub const TRACEPARENT: HeaderName = HeaderName::from_static("traceparent");

/// The fields of a W3C `traceparent` header value.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TraceParent {
    pub trace_id: String,
    pub parent_id: String,
    pub sampled: bool,
}

impl TraceParent {
    /// A sampled trace context with random trace and parent ids.
    pub fn random() -> Self {
        Self {
            trace_id: format!("{:032x}", rand::random::<u128>()),
            parent_id: format!("{:016x}", rand::random::<u64>()),
            sampled: true,
        }
    }

    /// Parse a version `00` header value, panicking on any other format.
    pub fn parse(value: &[u8]) -> Self {
        let value = std::str::from_utf8(value).expect("traceparent is not utf-8");
        let fields: Vec<&str> = value.split('-').collect();
        let is_hex = |field: &str, len: usize| field.len() == len && field.bytes().all(|b| b.is_ascii_hexdigit());
        assert!(
            fields.len() == 4
                && fields[0] == "00"
                && is_hex(fields[1], 32)
                && is_hex(fields[2], 16)
                && is_hex(fields[3], 2),
            "malformed traceparent {value:?}"
        );
        assert_ne!(fields[1], "0".repeat(32), "traceparent has an invalid trace id");
        assert_ne!(fields[2], "0".repeat(16), "traceparent has an invalid parent id");

        Self {
            trace_id: fields[1].to_owned(),
            parent_id: fields[2].to_owned(),
            sampled: fields[3] == "01",
        }
    }

    pub fn to_header_value(&self) -> String {
        format!(
            "00-{}-{}-{}",
            self.trace_id,
            self.parent_id,
            if self.sampled { "01" } else { "00" }
        )
    }
}

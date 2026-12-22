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

use std::fmt::{self, Write as _};

use serde_json::Value;
use valuable::Valuable;

use super::types::{AccessLogEntry, Transport};

pub const TARGET_ACCESS_LOG: &str = "storage_service::access_log";

pub fn emit_structured_access_log_entry(entry: &AccessLogEntry<'_>) {
    tracing::info!(target: TARGET_ACCESS_LOG, r#type = "access", access = entry.as_value());
}

pub fn emit_plaintext_access_log_entry(entry: &AccessLogEntry<'_>) {
    tracing::info!(target: TARGET_ACCESS_LOG, "{}", PlaintextAccessLogEntry(entry));
}

struct PlaintextAccessLogEntry<'a, 'b>(&'a AccessLogEntry<'b>);

impl fmt::Display for PlaintextAccessLogEntry<'_, '_> {
    fn fmt(&self, writer: &mut fmt::Formatter<'_>) -> fmt::Result {
        let entry = self.0;
        let transport = match entry.transport {
            Transport::Rest => "REST",
            Transport::Grpc => "GRPC",
        };

        write!(
            writer,
            "access:\n  transport: {transport}\n  endpoint: {:?}",
            entry.endpoint
        )?;

        if let Some(operation) = entry.operation {
            write!(writer, "\n  operation: {:?}", <&str>::from(operation))?;
        }

        let mut path = String::new();
        if let Some(request) = entry.request {
            if let Some(index) = request.index {
                write!(writer, "\n  request.index: {index}")?;
            }

            path.push_str("request.detail");
            write_metadata(writer, &mut path, &request.params)?;
        }

        write!(writer, "\n  response.status: {}", entry.response.status)?;
        if let Some(detail) = entry.response.detail {
            path.clear();
            path.push_str("response.detail");
            write_metadata(writer, &mut path, detail)?;
        }

        if let Some(index) = entry.response.index {
            write!(writer, "\n  response.index: {index}")?;
        }

        if let Some(is_final) = entry.response.is_final {
            write!(writer, "\n  response.final: {is_final}")?;
        }

        for (name, value) in entry.headers {
            write!(writer, "\n  {name}: {value:?}")?;
        }

        Ok(())
    }
}

fn write_metadata(writer: &mut impl fmt::Write, path: &mut String, value: &Value) -> fmt::Result {
    match value {
        Value::Object(properties) if !properties.is_empty() => {
            let length = path.len();
            for (name, value) in properties {
                write_property_path(path, name)?;
                write_metadata(writer, path, value)?;

                path.truncate(length);
            }
        },
        Value::Array(items) if !items.is_empty() => {
            let length = path.len();
            for (index, value) in items.iter().enumerate() {
                write!(path, ".{index}")?;
                write_metadata(writer, path, value)?;

                path.truncate(length);
            }
        },
        Value::String(value) => write!(writer, "\n  {path}: {value:?}")?,
        _ => write!(writer, "\n  {path}: {value}")?,
    }

    Ok(())
}

fn write_property_path(writer: &mut impl fmt::Write, name: &str) -> fmt::Result {
    if !name.is_empty() && name.bytes().all(|byte| byte.is_ascii_alphanumeric() || byte == b'_') {
        write!(writer, ".{name}")
    } else {
        write!(writer, ".{name:?}")
    }
}

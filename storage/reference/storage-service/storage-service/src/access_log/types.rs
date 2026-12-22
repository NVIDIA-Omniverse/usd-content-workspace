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

use std::{collections::HashMap, sync::Arc};

use serde::Serialize;
use serde_json::Value;
use valuable::{Listable, Mappable, Valuable, Value as ValuableValue, Visit};

use super::transport::operations::Operation;

pub type AccessLogEmitter = Arc<dyn Fn(&AccessLogEntry<'_>) + Send + Sync>;

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "UPPERCASE")]
pub enum Transport {
    Rest,
    Grpc,
}

impl Valuable for Transport {
    fn as_value(&self) -> ValuableValue<'_> {
        ValuableValue::String(match self {
            Self::Rest => "REST",
            Self::Grpc => "GRPC",
        })
    }

    fn visit(&self, visit: &mut dyn Visit) {
        visit.visit_value(self.as_value());
    }
}

#[derive(Serialize)]
pub struct AccessLogEntry<'a> {
    pub transport: Transport,
    pub endpoint: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub operation: Option<Operation>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub request: Option<&'a LogicalRequest>,
    pub response: LogicalResponse<'a>,
    #[serde(flatten)]
    pub headers: &'a HashMap<String, String>,
}

impl Valuable for AccessLogEntry<'_> {
    fn as_value(&self) -> ValuableValue<'_> {
        ValuableValue::Mappable(self)
    }

    fn visit(&self, visit: &mut dyn Visit) {
        visit.visit_entry("transport".as_value(), self.transport.as_value());
        visit.visit_entry("endpoint".as_value(), self.endpoint.as_value());
        if let Some(operation) = self.operation {
            visit.visit_entry("operation".as_value(), <&str>::from(operation).as_value());
        }

        if let Some(request) = self.request {
            visit.visit_entry("request".as_value(), request.as_value());
        }

        visit.visit_entry("response".as_value(), self.response.as_value());
        for (name, value) in self.headers {
            visit.visit_entry(name.as_value(), value.as_value());
        }
    }
}

impl Mappable for AccessLogEntry<'_> {
    fn size_hint(&self) -> (usize, Option<usize>) {
        let len = 3 + usize::from(self.operation.is_some()) + usize::from(self.request.is_some()) + self.headers.len();

        (len, Some(len))
    }
}

#[derive(Serialize)]
pub struct LogicalRequest {
    pub params: Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub index: Option<usize>,
}

impl Valuable for LogicalRequest {
    fn as_value(&self) -> ValuableValue<'_> {
        ValuableValue::Mappable(self)
    }

    fn visit(&self, visit: &mut dyn Visit) {
        visit.visit_entry("params".as_value(), JsonValue(&self.params).as_value());
        if let Some(index) = self.index {
            visit.visit_entry("index".as_value(), index.as_value());
        }
    }
}

impl Mappable for LogicalRequest {
    fn size_hint(&self) -> (usize, Option<usize>) {
        let len = 1 + usize::from(self.index.is_some());

        (len, Some(len))
    }
}

#[derive(Serialize)]
pub struct LogicalResponse<'a> {
    pub status: u32,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub detail: Option<&'a Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub index: Option<usize>,
    #[serde(rename = "final", skip_serializing_if = "Option::is_none")]
    pub is_final: Option<bool>,
}

impl Valuable for LogicalResponse<'_> {
    fn as_value(&self) -> ValuableValue<'_> {
        ValuableValue::Mappable(self)
    }

    fn visit(&self, visit: &mut dyn Visit) {
        visit.visit_entry("status".as_value(), self.status.as_value());
        if let Some(detail) = self.detail {
            visit.visit_entry("detail".as_value(), JsonValue(detail).as_value());
        }

        if let Some(index) = self.index {
            visit.visit_entry("index".as_value(), index.as_value());
        }

        if let Some(is_final) = self.is_final {
            visit.visit_entry("final".as_value(), is_final.as_value());
        }
    }
}

impl Mappable for LogicalResponse<'_> {
    fn size_hint(&self) -> (usize, Option<usize>) {
        let len = 1
            + usize::from(self.detail.is_some())
            + usize::from(self.index.is_some())
            + usize::from(self.is_final.is_some());

        (len, Some(len))
    }
}

struct JsonValue<'a>(&'a Value);

impl Valuable for JsonValue<'_> {
    fn as_value(&self) -> ValuableValue<'_> {
        match self.0 {
            Value::Null => ValuableValue::Unit,
            Value::Bool(value) => value.as_value(),
            Value::Number(value) => {
                if let Some(value) = value.as_i64() {
                    ValuableValue::I64(value)
                } else if let Some(value) = value.as_u64() {
                    ValuableValue::U64(value)
                } else {
                    ValuableValue::F64(value.as_f64().unwrap())
                }
            },
            Value::String(value) => value.as_value(),
            Value::Array(_) => ValuableValue::Listable(self),
            Value::Object(_) => ValuableValue::Mappable(self),
        }
    }

    fn visit(&self, visit: &mut dyn Visit) {
        match self.0 {
            Value::Array(items) => {
                for item in items {
                    visit.visit_value(JsonValue(item).as_value());
                }
            },
            Value::Object(properties) => {
                for (name, value) in properties {
                    visit.visit_entry(name.as_value(), JsonValue(value).as_value());
                }
            },
            _ => visit.visit_value(self.as_value()),
        }
    }
}

impl Listable for JsonValue<'_> {
    fn size_hint(&self) -> (usize, Option<usize>) {
        let len = self.0.as_array().map_or(0, Vec::len);

        (len, Some(len))
    }
}

impl Mappable for JsonValue<'_> {
    fn size_hint(&self) -> (usize, Option<usize>) {
        let len = self.0.as_object().map_or(0, serde_json::Map::len);

        (len, Some(len))
    }
}

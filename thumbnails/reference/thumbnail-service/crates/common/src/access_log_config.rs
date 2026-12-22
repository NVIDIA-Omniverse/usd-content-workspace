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

//! Orchestrator access logging configuration and shared log field sanitization.

use clap::{ArgAction, Args};
use std::{collections::BTreeMap, sync::OnceLock};

const MAX_COPIED_FIELD_CHARS: usize = 2048;

/// Bound copied log fields to 2048 Unicode characters, as in the API schema.
pub fn exceeds_log_field_limit(value: &str) -> bool {
    value.chars().nth(MAX_COPIED_FIELD_CHARS).is_some()
}

/// Keep a bounded scheme, host and path for diagnostics. Pass the original address to Storage.
pub fn redact_address_for_log(address: &str) -> String {
    if exceeds_log_field_limit(address) {
        return "[resource address too long]".to_owned();
    }
    if address.is_empty() {
        return String::new();
    }
    if let Ok(mut url) = reqwest::Url::parse(address) {
        if !url.cannot_be_a_base() {
            let _ = url.set_username("");
            let _ = url.set_password(None);
            url.set_query(None);
            url.set_fragment(None);
            let stripped: String = url.into();
            return if exceeds_log_field_limit(&stripped) {
                "[resource address too long]".to_owned()
            } else {
                stripped
            };
        }
    }
    // Malformed authorities and opaque URLs cannot be safely decomposed into
    // credentials versus address. Parameters are logged before validation, so
    // never fall back to copying their raw text into a record or echoed error.
    "[invalid resource address]".to_owned()
}

pub const CREDENTIAL_HEADERS: &[&str] = &[
    "authorization",
    "cookie",
    "proxy-authorization",
    "set-cookie",
];
pub const RESERVED_ACCESS_FIELDS: &[&str] =
    &["transport", "operation", "endpoint", "request", "response"];

#[derive(Args, Clone, Debug, Default)]
pub struct AccessLogArgs {
    #[arg(long, env = "ACCESS_LOG_ENABLED", default_value_t = false, action = ArgAction::Set, value_parser = crate::config::parse_boolish)]
    pub access_log_enabled: bool,
    #[arg(long, env = "ACCESS_LOG_HEADERS", default_value = "{}")]
    pub access_log_headers: String,
    #[arg(skip)]
    headers: OnceLock<BTreeMap<String, String>>,
}

impl AccessLogArgs {
    pub fn headers(&self) -> Result<&BTreeMap<String, String>, String> {
        if let Some(headers) = self.headers.get() {
            return Ok(headers);
        }
        let mut headers = if self.access_log_enabled {
            serde_json::from_str::<BTreeMap<String, String>>(&self.access_log_headers).map_err(
                |error| format!("ACCESS_LOG_HEADERS must be a JSON object of strings: {error}"),
            )?
        } else {
            BTreeMap::new()
        };
        headers.retain(|field, header| {
            *header = header.to_ascii_lowercase();
            let ignored = CREDENTIAL_HEADERS.contains(&header.as_str())
                || RESERVED_ACCESS_FIELDS.contains(&field.as_str());
            if ignored {
                tracing::warn!(
                    field,
                    header,
                    "Ignoring credential or reserved ACCESS_LOG_HEADERS entry"
                );
            }
            !ignored
        });
        let _ = self.headers.set(headers);
        Ok(self.headers.get().expect("headers initialized"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use clap::Parser;
    #[derive(Parser)]
    struct Config {
        #[command(flatten)]
        access: AccessLogArgs,
    }

    #[test]
    fn disabled_access_logging_does_not_parse_the_header_map() {
        let args = Config::try_parse_from(["test", "--access-log-headers", "not json"]).unwrap();
        assert!(args.access.headers().unwrap().is_empty());
    }

    #[test]
    fn enabled_access_logging_rejects_malformed_maps() {
        for value in ["not json", "[]", r#"{"ip": 1}"#] {
            let args = Config::try_parse_from([
                "test",
                "--access-log-enabled",
                "true",
                "--access-log-headers",
                value,
            ])
            .unwrap();
            assert!(args
                .access
                .headers()
                .unwrap_err()
                .contains("ACCESS_LOG_HEADERS"));
        }
    }

    #[test]
    fn access_header_map_normalizes_names_and_drops_credentials_and_reserved_fields() {
        let mut map = BTreeMap::from([("ip".to_owned(), "X-Forwarded-For".to_owned())]);
        for header in CREDENTIAL_HEADERS {
            map.insert(format!("field-{header}"), header.to_uppercase());
        }
        for field in RESERVED_ACCESS_FIELDS {
            map.insert(field.to_string(), "x-value".to_owned());
        }
        let value = serde_json::to_string(&map).unwrap();
        let args = Config::try_parse_from([
            "test",
            "--access-log-enabled",
            "true",
            "--access-log-headers",
            &value,
        ])
        .unwrap();
        assert_eq!(
            args.access.headers().unwrap(),
            &BTreeMap::from([("ip".to_owned(), "x-forwarded-for".to_owned())])
        );
    }
}

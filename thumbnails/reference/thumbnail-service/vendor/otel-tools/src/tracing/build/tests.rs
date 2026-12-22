// SPDX-FileCopyrightText: Copyright (c) 2024-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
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

use super::{EnvFilterSource, TracingConfig, env_filter_opt, env_filter_req};
use crate::testing::{assert_matches, unsafe_env};
use otel_asserts::tracing::TraceCapture;

#[test]
fn env_filter_opt_valid() {
    let filter = env_filter_opt("test", "info");
    assert_matches!(filter, Some(_));
}

#[test]
fn env_filter_opt_empty() {
    let filter = env_filter_opt("test", "");
    assert_matches!(filter, None);
}

#[test]
fn env_filter_opt_invalid() {
    let filter = env_filter_opt("test", "[");
    assert_matches!(filter, None);
}

#[test]
fn env_filter_req_valid() {
    env_filter_req("test", "info");
}

#[test]
#[should_panic(expected = "test filter directives is empty (did you mean `off`?)")]
fn env_filter_req_empty() {
    env_filter_req("test", "");
}

#[test]
#[should_panic(expected = "test filter directives `[` are invalid: invalid filter directive")]
fn env_filter_req_invalid() {
    env_filter_req("test", "[");
}

#[test]
fn env_filter_source_dirs_valid() {
    EnvFilterSource {
        dirs: Some("info"),
        src: "test",
    }
    .parse("[");
}

#[test]
fn env_filter_source_dirs_invalid() {
    EnvFilterSource {
        dirs: Some("["),
        src: "test",
    }
    .parse("info");
}

#[test]
fn env_filter_source_dirs_default() {
    EnvFilterSource {
        dirs: None,
        src: "test",
    }
    .parse("info");
}

#[test]
fn json_fields_survive_writer_replacement_and_reach_console_layer() {
    // SAFETY: only safe due to `cargo nextest`/per-process isolation
    unsafe_env! {}

    let config = TracingConfig::from_env();
    let buf = TraceCapture::new();
    let subscriber = config
        .subscriber()
        .with_json_fields(["access"])
        .with_make_writer(buf.clone())
        .build_subscriber("json-fields-test");
    let value = serde_json::json!({"transport": "REST"});
    tracing::subscriber::with_default(subscriber, || {
        tracing::info!(access = %value, other = %value, "object");
    });

    let output = buf.take();
    let json: serde_json::Value = serde_json::from_str(&output).unwrap();
    assert_eq!(json["access"], value);
    assert_eq!(json["other"], value.to_string());
}

#[test]
fn json_fields_are_opt_in_through_subscriber_builder() {
    // SAFETY: only safe due to `cargo nextest`/per-process isolation
    unsafe_env! {}

    let config = TracingConfig::from_env();
    let buf = TraceCapture::new();
    let subscriber = config
        .subscriber()
        .with_make_writer(buf.clone())
        .build_subscriber("json-fields-test");
    let value = serde_json::json!({"transport": "REST"});
    tracing::subscriber::with_default(subscriber, || {
        tracing::info!(access = %value, "plain");
    });

    let output = buf.take();
    let json: serde_json::Value = serde_json::from_str(&output).unwrap();
    assert_eq!(json["access"], value.to_string());
}

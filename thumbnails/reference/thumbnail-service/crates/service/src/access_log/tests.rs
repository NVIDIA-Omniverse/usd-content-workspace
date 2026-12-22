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

use super::*;
use axum::body::{to_bytes, Body};

mod review;

fn config() -> AccessLogArgs {
    let mut config = AccessLogArgs::default();
    config.access_log_enabled = true;
    config.access_log_headers = "{}".into();
    config
}
fn completion(grpc: bool) -> Completion {
    Completion::new(
        grpc,
        "GET /v1alpha/thumbnails".into(),
        Some("getThumbnails"),
        &HeaderMap::new(),
        &config(),
    )
}

#[tokio::test]
async fn envelope_combines_shared_params_with_each_item_and_uses_input_indexes() {
    let mut guard = completion(false);
    // This test inspects records directly; dropping it must not log a cancellation.
    guard.emitted = true;
    COLLECTOR
        .scope(guard.state.clone(), async {
            AccessLog::params(
                json!({"resource_address": "https://example.com/source?sig=secret#fragment"}),
            );
            AccessLog::items(vec![
                json!({"specification": {"width": 8}}),
                json!({"specification": {"width": 8}}),
            ]);
            AccessLog::item_detail(1, json!({"message": "second publish failed"}));
        })
        .await;
    let records = guard.records(202, None);
    assert_eq!(records.len(), 2);
    for (index, record) in records.iter().enumerate() {
        assert_eq!(
            record["request"]["params"]["resource_address"],
            "https://example.com/source"
        );
        assert_eq!(record["request"]["params"]["specification"]["width"], 8);
        assert_eq!(record["request"]["index"], index);
    }
    assert!(records[0]["response"].get("detail").is_none());
    assert_eq!(
        records[1]["response"]["detail"]["message"],
        "second publish failed"
    );
}

#[tokio::test]
async fn whole_call_failure_overrides_every_item_and_middleware_message() {
    let mut guard = completion(false);
    guard.emitted = true;
    COLLECTOR
        .scope(guard.state.clone(), async {
            AccessLog::params(json!({"resource_address": ""}));
            AccessLog::items(vec![json!({"width": 1}), json!({"width": 2})]);
            AccessLog::item_detail(0, json!({"message": "item"}));
            AccessLog::fail("handler failure");
        })
        .await;
    for record in guard.records(400, Some("middleware failure".into())) {
        assert_eq!(
            record["response"]["detail"],
            json!({"message": "handler failure"})
        );
    }
}

#[tokio::test]
async fn a_single_item_has_no_index_and_empty_detail_is_omitted() {
    let mut guard = completion(false);
    guard.emitted = true;
    COLLECTOR
        .scope(guard.state.clone(), async {
            AccessLog::params(json!({"resource_address": "file-storage://files/a"}));
            AccessLog::items(vec![json!({"width": 4})]);
            AccessLog::detail(json!({}));
        })
        .await;
    let records = guard.records(202, None);
    assert_eq!(records.len(), 1);
    assert!(records[0]["request"].get("index").is_none());
    assert!(records[0]["response"].get("detail").is_none());
}

#[tokio::test]
async fn call_level_errors_have_no_request_and_bare_details_are_wrapped() {
    let mut guard = completion(true);
    guard.emitted = true;
    COLLECTOR
        .scope(guard.state.clone(), async {
            AccessLog::detail(json!("bad request"));
        })
        .await;
    let record = &guard.records(3, None)[0];
    assert!(record.get("request").is_none());
    assert_eq!(
        record["response"]["detail"],
        json!({"message":"bad request", "code":"INVALID_ARGUMENT"})
    );
}

#[test]
fn configured_headers_keep_binary_metadata_and_cannot_override_reserved_fields() {
    let mut config = config();
    config.access_log_headers = r#"{"caller":"X-Caller", "binary":"x-data-bin", "endpoint":"x-caller", "token":"authorization"}"#.into();
    let mut headers = HeaderMap::new();
    headers.insert("x-caller", "caller".parse().unwrap());
    headers.insert("x-data-bin", "AAEC".parse().unwrap());
    headers.insert("authorization", "Bearer secret".parse().unwrap());
    let mut guard = Completion::new(true, "/method".into(), None, &headers, &config);
    guard.emitted = true;
    let record = &guard.records(0, None)[0];
    assert_eq!(record["caller"], "caller");
    assert_eq!(record["binary"], "AAEC");
    assert_eq!(record["endpoint"], "/method");
    assert!(record.get("token").is_none());
}

#[test]
fn identities_and_signed_address_queries_are_removed_recursively() {
    let mut params = json!({"thumbnail":{"resource_address":"https://alice:secret@example.com/a?sig=secret#f", "resource_identity":"identity-secret"}, "resource_address":"invalid address?secret#f"});
    sanitize_params(&mut params);
    assert_eq!(
        params,
        json!({"thumbnail":{"resource_address":"https://example.com/a"}, "resource_address":"[invalid resource address]"})
    );
}

#[test]
fn grpc_timeouts_accept_each_wire_unit_and_reject_invalid_values() {
    for (value, duration) in [
        ("1H", Duration::from_secs(3600)),
        ("1M", Duration::from_secs(60)),
        ("1S", Duration::from_secs(1)),
        ("1m", Duration::from_millis(1)),
        ("1u", Duration::from_micros(1)),
        ("1n", Duration::from_nanos(1)),
    ] {
        assert_eq!(grpc_timeout(value), Some(duration));
    }
    for value in ["", "1", "1x", "123456789S"] {
        assert!(grpc_timeout(value).is_none());
    }
}

#[test]
fn head_uses_the_get_operation_and_unknown_methods_have_no_operation() {
    assert_eq!(
        rest_operation(&Method::HEAD, "/v1alpha/thumbnails"),
        Some("getThumbnails")
    );
    assert_eq!(rest_operation(&Method::PUT, "/v1alpha/associations"), None);
}
#[derive(Clone, Default)]
struct LogWriter(Arc<Mutex<Vec<u8>>>);
impl std::io::Write for LogWriter {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(bytes);
        Ok(bytes.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}
impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for LogWriter {
    type Writer = Self;
    fn make_writer(&'a self) -> Self {
        self.clone()
    }
}
fn capture() -> (tracing::Dispatch, LogWriter) {
    let writer = LogWriter::default();
    let subscriber = tracing_subscriber::fmt()
        .json()
        .with_writer(writer.clone())
        .finish();
    (
        thumbnail_common::test_fixtures::tracing_capture::dispatch(subscriber),
        writer,
    )
}
fn captured(writer: &LogWriter) -> Vec<Value> {
    String::from_utf8(writer.0.lock().unwrap().clone())
        .unwrap()
        .lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .filter(|line| line["target"] == "access")
        .map(|line| {
            if line["access"].is_object() {
                line["access"].clone()
            } else {
                serde_json::from_str(line["fields"]["access"].as_str().unwrap()).unwrap()
            }
        })
        .collect()
}

#[test]
fn grpc_status_messages_are_decoded_and_completion_emits_only_once() {
    let (dispatch, writer) = capture();
    tracing::dispatcher::with_default(&dispatch, || {
        let mut guard = completion(true);
        COLLECTOR.sync_scope(guard.state.clone(), || {
            AccessLog::params(json!({"resource_address": ""}));
        });
        let mut headers = HeaderMap::new();
        headers.insert("grpc-status", "3".parse().unwrap());
        headers.insert(
            "grpc-message",
            "%22resource_address%22%20is%20required.".parse().unwrap(),
        );
        assert!(guard.grpc_status(&headers));
        guard.emit(13, Some("second emission".into()));
    });
    let records = captured(&writer);
    assert_eq!(records.len(), 1);
    assert_eq!(
        records[0]["response"]["detail"],
        json!({"code":"INVALID_ARGUMENT", "message":"\"resource_address\" is required."})
    );
}

#[tokio::test]
async fn completion_drop_preserves_params_and_reports_cancellation_deadline_and_panic() {
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer) = capture();
    async {
        for grpc in [false, true] {
            let guard = completion(grpc);
            COLLECTOR
                .scope(guard.state.clone(), async {
                    AccessLog::params(
                        json!({"resource_address":"https://storage.example/source.png"}),
                    );
                })
                .await;
            drop(guard);
        }
        let mut guard = completion(true);
        guard.deadline = Some(Instant::now());
        drop(guard);
        for grpc in [false, true] {
            let _ = std::panic::catch_unwind(|| {
                let _guard = completion(grpc);
                panic!("injected panic");
            });
        }
    }
    .with_subscriber(dispatch)
    .await;
    let records = captured(&writer);
    assert_eq!(records.len(), 5);
    assert_eq!(
        records
            .iter()
            .map(|r| r["response"]["status"].as_u64().unwrap())
            .collect::<Vec<_>>(),
        vec![499, 1, 4, 500, 13]
    );
    assert_eq!(
        records[0]["request"]["params"]["resource_address"],
        "https://storage.example/source.png"
    );
    assert_eq!(
        records[1]["request"]["params"]["resource_address"],
        "https://storage.example/source.png"
    );
}

#[tokio::test]
async fn rest_routes_record_call_level_errors_and_keep_infrastructure_silent() {
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer) = capture();
    let unauthorized_message = async {
        let mut state = crate::http::tests::test_app_state();
        let mut runtime = state.runtime.clone();
        runtime.access_log = config();
        state.runtime = Box::leak(Box::new(runtime));
        let router = crate::http::app(state);
        let mut unauthorized_message = None;
        for (method, uri, expected) in [
            ("GET", "/v1alpha/unknown?sig=abc", 404),
            ("PUT", "/v1alpha/associations", 405),
            ("GET", "/v1alpha/thumbnails", 401),
            ("HEAD", "/v1alpha/thumbnails", 401),
            ("GET", "/health", 200),
            ("GET", "/health/live", 200),
            ("GET", "/swagger-ui", 303),
            ("GET", "/api-docs/openapi.json", 200),
        ] {
            let response = router
                .clone()
                .oneshot(
                    axum::http::Request::builder()
                        .method(method)
                        .uri(uri)
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status().as_u16(), expected);
            if method == "GET" && expected == 401 {
                let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
                unauthorized_message =
                    Some(serde_json::from_slice::<Value>(&body).unwrap()["error_message"].clone());
            } else if method == "HEAD" {
                assert!(to_bytes(response.into_body(), usize::MAX)
                    .await
                    .unwrap()
                    .is_empty());
            }
        }
        unauthorized_message.expect("unauthenticated GET returns an error message")
    }
    .with_subscriber(dispatch)
    .await;
    let records = captured(&writer);
    assert_eq!(records.len(), 4);
    assert_eq!(records[0]["endpoint"], "GET /v1alpha/unknown");
    assert!(records[0].get("request").is_none());
    assert!(records[0].get("operation").is_none());
    assert!(records[1].get("operation").is_none());
    for record in &records[2..] {
        assert_eq!(record["operation"], "getThumbnails");
        assert_eq!(record["response"]["status"], 401);
        assert_eq!(
            record["response"]["detail"]["message"],
            unauthorized_message
        );
        assert!(record.get("request").is_none());
    }
    assert_eq!(records[2]["endpoint"], "GET /v1alpha/thumbnails");
    assert_eq!(records[3]["endpoint"], "HEAD /v1alpha/thumbnails");
    assert!(!serde_json::to_string(&records).unwrap().contains("sig=abc"));
}

#[tokio::test]
async fn rest_validation_records_parsed_params_and_uses_the_returned_error_message() {
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer) = capture();
    let messages = async {
        let mut state = crate::http::tests::test_app_state();
        let mut runtime = state.runtime.clone();
        runtime.access_log = config();
        state.runtime = Box::leak(Box::new(runtime));
        let router = crate::http::app(state);
        let mut messages = Vec::new();
        for (method, uri, body) in [
            (
                "GET",
                "/v1alpha/thumbnails?association_target_resource_address=",
                "",
            ),
            (
                "POST",
                "/v1alpha/thumbnails",
                "{\"resource_address\":\"\",\"specifications\":[]}",
            ),
            ("POST", "/v1alpha/thumbnails", "not json"),
        ] {
            let response = router
                .clone()
                .oneshot(
                    axum::http::Request::builder()
                        .method(method)
                        .uri(uri)
                        .header("authorization", "Bearer test-token")
                        .header("content-type", "application/json")
                        .body(Body::from(body))
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), 400);
            let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
            messages.push(serde_json::from_slice::<Value>(&body).unwrap()["error_message"].clone());
        }
        messages
    }
    .with_subscriber(dispatch)
    .await;
    let records = captured(&writer);
    assert_eq!(records.len(), 3);
    for (record, message) in records.iter().take(2).zip(messages) {
        assert_eq!(record["response"]["detail"]["message"], message);
    }
    assert_eq!(
        records[2]["response"]["detail"]["message"],
        "Invalid JSON syntax"
    );
    assert_eq!(
        records[0]["request"]["params"]["association_target_resource_address"],
        ""
    );
    assert_eq!(records[1]["request"]["params"]["resource_address"], "");
    assert!(records[2].get("request").is_none());
}

#[tokio::test]
async fn url_credentials_are_removed_from_params_and_echoed_errors() {
    use tracing::instrument::WithSubscriber as _;
    for grpc in [false, true] {
        for fallback in [false, true] {
            for (address, expected) in [
                ("https://alice:secret@storage.example/a.png", "https://storage.example/a.png"),
                ("https://alice@storage.example/a.png", "https://storage.example/a.png"),
                ("https://al%69ce:se%63ret@storage.example/a.png?sig=signed-token#private-fragment", "https://storage.example/a.png"),
                ("https://alice:secret@bad host/a.png?sig=signed-token#private-fragment", "[invalid resource address]"),
                ("alice:secret@storage.example/a.png?sig=signed-token#private-fragment", "[invalid resource address]"),
            ] {
                let (dispatch, writer) = capture();
                async {
                    let mut guard = completion(grpc);
                    let message = format!("write failed for {address}");
                    COLLECTOR
                        .scope(guard.state.clone(), async {
                            AccessLog::create_params(address, Vec::new());
                            if !fallback {
                                AccessLog::fail(message.clone());
                            }
                        })
                        .await;
                    guard.emit(if grpc { 3 } else { 400 }, fallback.then_some(message));
                }
                .with_subscriber(dispatch)
                .await;
                let records = captured(&writer);
                assert_eq!(records.len(), 1);
                assert_eq!(
                    records[0]["request"]["params"]["resource_address"],
                    expected
                );
                assert_eq!(
                    records[0]["response"]["detail"]["message"],
                    format!("write failed for {expected}")
                );
                let output = String::from_utf8(writer.0.lock().unwrap().clone()).unwrap();
                for excluded in [
                    "alice",
                    "secret",
                    "al%69ce",
                    "se%63ret",
                    "signed-token",
                    "private-fragment",
                ] {
                    assert!(
                        !output.contains(excluded),
                        "leaked {excluded} into an access line"
                    );
                }
            }
        }
    }
}

#[tokio::test]
async fn rest_json_rejection_logs_only_the_category_and_known_field() {
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    let rejected = "https://alice:secret@storage.example/a.png?sig=private-token";
    for uri in ["/v1alpha/thumbnails", "/v1alpha/associations"] {
        let body = if uri.ends_with("thumbnails") {
            json!({"resource_address":"https://storage.example/source.png","specifications":[{
                "image_to_image":{"width":64,"height":64,"encoding_format":rejected}
            }]})
        } else {
            json!({"thumbnail":{"resource_address":"https://storage.example/thumb.png"},
                "association_target":{"resource_address":"https://storage.example/source.png"},
                "target_type":"FOLDER", "specification":{"type":"MANUAL","width":64,"height":64,"encoding_format":rejected}})
        };
        let (dispatch, writer) = capture();
        async {
            let mut expected = None;
            for enabled in [false, true] {
                let mut state = crate::http::tests::test_app_state();
                let mut runtime = state.runtime.clone();
                runtime.access_log = config();
                runtime.access_log.access_log_enabled = enabled;
                state.runtime = Box::leak(Box::new(runtime));
                let response = crate::http::app(state)
                    .oneshot(
                        axum::http::Request::builder()
                            .method("POST")
                            .uri(uri)
                            .header("authorization", "Bearer test-token")
                            .header("content-type", "application/json")
                            .body(Body::from(body.to_string()))
                            .unwrap(),
                    )
                    .await
                    .unwrap();
                assert_eq!(response.status(), 400);
                let bytes = to_bytes(response.into_body(), usize::MAX).await.unwrap();
                let error = serde_json::from_slice::<Value>(&bytes).unwrap();
                assert!(error["error_message"].as_str().unwrap().contains(rejected));
                // Enabling access logging must not change the caller's response.
                if enabled {
                    assert_eq!(Some(bytes), expected);
                } else {
                    expected = Some(bytes);
                }
            }
        }
        .with_subscriber(dispatch)
        .await;
        let records = captured(&writer);
        assert_eq!(records.len(), 1);
        assert!(records[0].get("request").is_none());
        assert_eq!(
            records[0]["response"]["detail"]["message"],
            if uri.ends_with("thumbnails") {
                "Invalid JSON data (field: encoding_format)"
            } else {
                // Serde's tagged association specification reports the parent
                // field; do not recover deeper paths by parsing unsafe text.
                "Invalid JSON data (field: specification)"
            }
        );
        let output = String::from_utf8(writer.0.lock().unwrap().clone()).unwrap();
        for excluded in ["alice", "secret", "storage.example", "private-token"] {
            assert!(
                !output.contains(excluded),
                "leaked {excluded} into an access line"
            );
        }
    }
}

#[tokio::test]
async fn rest_query_rejection_does_not_log_the_rejected_value() {
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    let rejected = "https://storage.example/a.png?sig=private-query-token";
    for (method, path, field) in [
        ("GET", "/v1alpha/thumbnails", "encoding_format"),
        ("DELETE", "/v1alpha/associations", "target_type"),
    ] {
        let mut params = vec![
            (
                "association_target_resource_address",
                "https://storage.example/source.png",
            ),
            (field, rejected),
        ];
        if method == "DELETE" {
            params.push((
                "thumbnail_resource_address",
                "https://storage.example/thumb.png",
            ));
        }
        let query = serde_urlencoded::to_string(params).unwrap();
        let (dispatch, writer) = capture();
        async {
            let mut expected = None;
            for enabled in [false, true] {
                let mut state = crate::http::tests::test_app_state();
                let mut runtime = state.runtime.clone();
                runtime.access_log = config();
                runtime.access_log.access_log_enabled = enabled;
                state.runtime = Box::leak(Box::new(runtime));
                let response = crate::http::app(state)
                    .oneshot(
                        axum::http::Request::builder()
                            .method(method)
                            .uri(format!("{path}?{query}"))
                            .header("authorization", "Bearer test-token")
                            .body(Body::empty())
                            .unwrap(),
                    )
                    .await
                    .unwrap();
                assert_eq!(response.status(), 400);
                let bytes = to_bytes(response.into_body(), usize::MAX).await.unwrap();
                assert!(
                    serde_json::from_slice::<Value>(&bytes).unwrap()["error_message"]
                        .as_str()
                        .unwrap()
                        .contains(rejected)
                );
                if enabled {
                    assert_eq!(Some(bytes), expected);
                } else {
                    expected = Some(bytes);
                }
            }
        }
        .with_subscriber(dispatch)
        .await;
        let records = captured(&writer);
        assert_eq!(records.len(), 1);
        assert!(records[0].get("request").is_none());
        assert_eq!(
            records[0]["response"]["detail"]["message"],
            format!("Invalid query parameters (field: {field})")
        );
        let output = String::from_utf8(writer.0.lock().unwrap().clone()).unwrap();
        assert!(!output.contains("private-query-token"));
        assert!(!output.contains("storage.example"));
    }
}

#[test]
fn extractor_error_paths_never_copy_unknown_map_keys() {
    let rejected_key = "https://alice:secret@storage.example/?sig=private-key";
    let body = json!({(rejected_key): "not a number"});
    let rejection = axum::Json::<std::collections::BTreeMap<String, u32>>::from_bytes(
        body.to_string().as_bytes(),
    )
    .unwrap_err();
    assert_eq!(json_rejection_message(&rejection), "Invalid JSON data");
}

#[tokio::test]
async fn middleware_rejection_fallback_never_copies_unparsed_input() {
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    let rejected = "https://storage.example/a.png?sig=private-middleware-token";
    let body = json!({"resource_address":"https://storage.example/source.png","specifications":[{
        "image_to_image":{"width":64,"height":64,"encoding_format":rejected}
    }]});
    let raw_router = axum::Router::new()
        .route(
            "/v1alpha/thumbnails",
            axum::routing::post(
                |_payload: axum::Json<crate::http::CreateThumbnailsRequest>| async { "valid" },
            ),
        )
        .route(
            "/v1alpha/associations",
            axum::routing::post(move || async move {
                (
                    axum::http::StatusCode::BAD_REQUEST,
                    axum::Json(json!({"error_message":rejected})),
                )
            }),
        );
    for (uri, status) in [("/v1alpha/thumbnails", 422), ("/v1alpha/associations", 400)] {
        let (dispatch, writer) = capture();
        async {
            let mut expected = None;
            for enabled in [false, true] {
                let mut cfg = config();
                cfg.access_log_enabled = enabled;
                let router = raw_router
                    .clone()
                    .layer(axum::middleware::from_fn_with_state(cfg, rest_middleware));
                let response = router
                    .oneshot(
                        axum::http::Request::builder()
                            .method("POST")
                            .uri(uri)
                            .header("content-type", "application/json")
                            .body(Body::from(body.to_string()))
                            .unwrap(),
                    )
                    .await
                    .unwrap();
                assert_eq!(response.status().as_u16(), status);
                let bytes = to_bytes(response.into_body(), usize::MAX).await.unwrap();
                assert!(String::from_utf8_lossy(&bytes).contains(rejected));
                if enabled {
                    assert_eq!(Some(bytes), expected);
                } else {
                    expected = Some(bytes);
                }
            }
        }
        .with_subscriber(dispatch)
        .await;
        let records = captured(&writer);
        assert_eq!(records.len(), 1);
        assert!(records[0].get("request").is_none());
        assert_eq!(
            records[0]["response"]["detail"]["message"],
            format!("Request rejected: HTTP {status}")
        );
        let output = String::from_utf8(writer.0.lock().unwrap().clone()).unwrap();
        assert!(!output.contains("private-middleware-token"));
        assert!(!output.contains("storage.example"));
    }
}

fn traced_capture(
    filter: &str,
) -> (
    tracing::Dispatch,
    LogWriter,
    opentelemetry_sdk::trace::SdkTracerProvider,
    opentelemetry_sdk::trace::InMemorySpanExporter,
) {
    use opentelemetry::trace::TracerProvider as _;
    use tracing_subscriber::layer::{Layer as _, SubscriberExt as _};
    let writer = LogWriter::default();
    let exporter = opentelemetry_sdk::trace::InMemorySpanExporter::default();
    let provider = opentelemetry_sdk::trace::SdkTracerProvider::builder()
        .with_simple_exporter(exporter.clone())
        .build();
    let subscriber = tracing_subscriber::registry()
        .with(tracing_opentelemetry::layer().with_tracer(provider.tracer("access-test")))
        .with(
            otel_tools::layers::LoggingLayer::builder()
                .with_make_writer(writer.clone())
                .with_json_fields(["access"])
                .build()
                .with_filter(tracing_subscriber::EnvFilter::new(filter)),
        );
    (
        thumbnail_common::test_fixtures::tracing_capture::dispatch(subscriber),
        writer,
        provider,
        exporter,
    )
}
fn structured_lines(writer: &LogWriter) -> Vec<Value> {
    String::from_utf8(writer.0.lock().unwrap().clone())
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

#[tokio::test]
async fn rest_timeout_keeps_trace_correlation_under_the_quiet_filter() {
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer, provider, exporter) = traced_capture("error,server=info,access=info");
    async {
        let router = axum::Router::new()
            .route(
                "/v1alpha/thumbnails",
                axum::routing::get(|| async {
                    AccessLog::params(
                        json!({"resource_address":"https://storage.example/source.png"}),
                    );
                    std::future::pending::<()>().await;
                    "unreachable"
                }),
            )
            .layer(tower_http::timeout::TimeoutLayer::new(
                Duration::from_millis(1),
            ))
            .layer(axum::middleware::from_fn_with_state(
                config(),
                rest_middleware,
            ))
            .layer(axum_observability::server::trace::TowerTraceLayer::builder().build());
        let response = router
            .oneshot(
                axum::http::Request::builder()
                    .uri("/v1alpha/thumbnails")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), 408);
    }
    .with_subscriber(dispatch)
    .await;
    let lines = structured_lines(&writer);
    let access: Vec<_> = lines
        .iter()
        .filter(|line| line["type"] == "access")
        .collect();
    assert_eq!(access.len(), 1);
    assert!(access[0]["access"].is_object());
    assert_eq!(access[0]["access"]["response"]["status"], 408);
    assert_eq!(
        access[0]["access"]["request"]["params"],
        json!({"resource_address": "https://storage.example/source.png"})
    );
    assert_eq!(
        access[0]["access"]["response"]["detail"]["message"],
        "Request timed out"
    );
    let trace = access[0]["trace_id"]
        .as_str()
        .expect("quiet filter keeps the request span");
    provider.force_flush().unwrap();
    let spans = exporter.get_finished_spans().unwrap();
    assert!(spans
        .iter()
        .any(|span| span.span_context.trace_id().to_string() == trace
            && span
                .attributes
                .iter()
                .any(|a| a.key.as_str() == "http.response.status_code"
                    && a.value.to_string() == "408")));
}

async fn unary_request<M: prost::Message>(
    method: &str,
    message: M,
    auth: bool,
) -> axum::http::Response<AccessBody<tonic::body::Body>> {
    use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha::thumbnail_service_server::ThumbnailServiceServer;
    use tower::ServiceExt as _;
    let _ = crate::http::tests::test_app_state();
    let mut bytes = vec![0];
    bytes.extend_from_slice(&(message.encoded_len() as u32).to_be_bytes());
    bytes.extend(message.encode_to_vec());
    let mut request = axum::http::Request::builder()
        .method("POST")
        .uri(format!(
            "/nvidia.omniverse.thumbnail.v1alpha.ThumbnailService/{method}"
        ))
        .header("content-type", "application/grpc");
    if auth {
        request = request.header("authorization", "Bearer test-token");
    }
    AccessLogLayer(config())
        .layer(ThumbnailServiceServer::new(
            crate::grpc::ThumbnailServiceImpl::new(Arc::new(
                thumbnail_common::OutboundClients::for_tests(),
            )),
        ))
        .oneshot(request.body(Body::from(bytes)).unwrap())
        .await
        .unwrap()
}

#[tokio::test]
async fn grpc_success_reads_trailers_and_keeps_the_request_trace() {
    use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha as proto;
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer, _provider, _exporter) = traced_capture("error,server=info,access=info");
    async {
        let span = tracing::info_span!(target:"server", "grpc access test");
        use tracing::Instrument as _;
        async {
            let response = unary_request(
                "GetThumbnails",
                proto::GetThumbnailsRequest {
                    association_target_resource_address:
                        "https://access-test.example/no-thumbnails".into(),
                    ..Default::default()
                },
                true,
            )
            .await;
            assert!(structured_lines(&writer)
                .iter()
                .all(|line| line["type"] != "access"));
            let _ = to_bytes(Body::new(response.into_body()), usize::MAX)
                .await
                .unwrap();
        }
        .instrument(span)
        .await;
    }
    .with_subscriber(dispatch)
    .await;
    let lines = structured_lines(&writer);
    let records: Vec<_> = lines
        .iter()
        .filter(|line| line["type"] == "access")
        .collect();
    assert_eq!(records.len(), 1);
    assert!(records[0]["trace_id"].as_str().is_some());
    assert_eq!(records[0]["access"]["response"]["status"], 0);
    assert_eq!(records[0]["access"]["response"]["detail"]["code"], "OK");
    assert_eq!(records[0]["access"]["response"]["detail"]["item_count"], 0);
}

#[tokio::test]
async fn grpc_unauthenticated_call_records_status_without_request_params() {
    use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha as proto;
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer) = capture();
    let methods = [
        ("GetThumbnails", "getThumbnails"),
        ("CreateThumbnails", "createThumbnails"),
        ("AssociateThumbnail", "associateThumbnail"),
        ("DisassociateThumbnail", "disassociateThumbnail"),
    ];
    async {
        for (method, _) in methods {
            let response = match method {
                "GetThumbnails" => {
                    unary_request(
                        method,
                        proto::GetThumbnailsRequest {
                            association_target_resource_address:
                                "https://storage.example/private.png".into(),
                            ..Default::default()
                        },
                        false,
                    )
                    .await
                }
                "CreateThumbnails" => {
                    unary_request(method, proto::CreateThumbnailsRequest::default(), false).await
                }
                "AssociateThumbnail" => {
                    unary_request(method, proto::AssociateThumbnailRequest::default(), false).await
                }
                "DisassociateThumbnail" => {
                    unary_request(
                        method,
                        proto::DisassociateThumbnailRequest::default(),
                        false,
                    )
                    .await
                }
                _ => unreachable!(),
            };
            let status = tonic::Status::from_header_map(response.headers())
                .expect("unauthenticated unary response carries a trailers-only status");
            assert_eq!(status.code(), tonic::Code::Unauthenticated);
            assert_eq!(status.message(), "authentication token is required");
            let _ = to_bytes(Body::new(response.into_body()), usize::MAX)
                .await
                .unwrap();
        }
    }
    .with_subscriber(dispatch)
    .await;
    let records = captured(&writer);
    assert_eq!(records.len(), methods.len());
    for (record, (method, operation)) in records.iter().zip(methods) {
        assert_eq!(record["operation"], operation);
        assert_eq!(
            record["endpoint"],
            format!("/nvidia.omniverse.thumbnail.v1alpha.ThumbnailService/{method}")
        );
        assert_eq!(record["response"]["status"], 16);
        assert_eq!(
            record["response"]["detail"],
            json!({"code": "UNAUTHENTICATED", "message": "authentication token is required"})
        );
        assert!(record.get("request").is_none());
    }
}

#[tokio::test]
async fn grpc_trailers_only_errors_and_dropped_bodies_emit_once() {
    use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha as proto;
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer) = capture();
    async {
        let response = unary_request(
            "CreateThumbnails",
            proto::CreateThumbnailsRequest::default(),
            true,
        )
        .await;
        let _ = to_bytes(Body::new(response.into_body()), usize::MAX)
            .await
            .unwrap();
        let response =
            unary_request("Unknown", proto::CreateThumbnailsRequest::default(), false).await;
        let _ = to_bytes(Body::new(response.into_body()), usize::MAX)
            .await
            .unwrap();
        let response = unary_request(
            "GetThumbnails",
            proto::GetThumbnailsRequest {
                association_target_resource_address: "https://access-test.example/dropped-body"
                    .into(),
                ..Default::default()
            },
            true,
        )
        .await;
        drop(response);
    }
    .with_subscriber(dispatch)
    .await;
    let records = captured(&writer);
    assert_eq!(records.len(), 3);
    assert_eq!(records[0]["response"]["status"], 3);
    assert_eq!(records[0]["request"]["params"]["resource_address"], "");
    assert_eq!(records[1]["response"]["status"], 12);
    assert!(records[1].get("operation").is_none());
    assert_eq!(records[2]["response"]["status"], 1);
}

#[tokio::test]
async fn create_records_partial_failures_by_position_and_bounds_the_fanout() {
    use thumbnail_common::test_fixtures::{
        mock_publisher_server::{MockPublisherServer, PublisherBehavior},
        mock_storage_server::{mock_storage, unique_test_address},
    };
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    let valid = json!({"image_to_image":{"width":64,"height":64,"encoding_format":"PNG","transform_type":"FIT","crop_strategy":"CENTER","quality":85,"preserve_aspect_ratio":true}});
    let mut invalid = valid.clone();
    invalid["image_to_image"]["width"] = 0.into();
    for (label, specifications, fail_after, seed, expected_status, expected_records) in [
        (
            "duplicate",
            vec![valid.clone(), valid.clone()],
            1,
            true,
            202,
            2,
        ),
        ("single", vec![valid.clone()], usize::MAX, true, 202, 1),
        (
            "not-found",
            vec![valid.clone(), valid.clone()],
            usize::MAX,
            false,
            404,
            2,
        ),
        (
            "invalid-second",
            vec![valid.clone(), invalid],
            usize::MAX,
            true,
            400,
            2,
        ),
        (
            "over-bound",
            vec![valid.clone(); 1001],
            usize::MAX,
            true,
            400,
            1,
        ),
        ("defaults", vec![], usize::MAX, true, 202, 1),
        ("defaults-partial", vec![], 1, true, 202, 1),
    ] {
        let (dispatch, writer) = capture();
        async {
            let mut state = crate::http::tests::test_app_state();
            let source = unique_test_address(label);
            if seed {
                mock_storage().seed_blob(&source, vec![1]);
            }
            let publisher = MockPublisherServer::start_with(PublisherBehavior::RejectAfter {
                successes: fail_after,
                reason: "publish rejected".into(),
            })
            .await;
            state.outbound = Arc::new(thumbnail_common::OutboundClients {
                storage_channel: tonic::transport::Endpoint::from_shared(format!(
                    "http://{}",
                    state.runtime.endpoints.storage_grpc_endpoint
                ))
                .unwrap()
                .connect_lazy(),
                ..thumbnail_common::OutboundClients::for_tests_publishing_to(publisher.addr)
            });
            let mut runtime = state.runtime.clone();
            runtime.access_log = config();
            runtime.thumbnail_defaults.thumbnail_sizes = "64x64,128x128".parse().unwrap();
            state.runtime = Box::leak(Box::new(runtime));
            let response = crate::http::app(state)
                .oneshot(
                    axum::http::Request::builder()
                        .method("POST")
                        .uri("/v1alpha/thumbnails")
                        .header("authorization", "Bearer test-token")
                        .header("content-type", "application/json")
                        .body(Body::from(
                            json!({"resource_address":source,"specifications":specifications})
                                .to_string(),
                        ))
                        .unwrap(),
                )
                .await
                .unwrap();
            let status = response.status().as_u16();
            let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
            assert_eq!(
                status,
                expected_status,
                "{label}: {}",
                String::from_utf8_lossy(&body)
            );
            let records = captured(&writer);
            assert_eq!(records.len(), expected_records, "{label}");
            if expected_records == 2 {
                for (index, record) in records.iter().enumerate() {
                    assert_eq!(record["request"]["index"], index, "{label}");
                }
            } else {
                assert!(records[0]["request"].get("index").is_none(), "{label}");
            }
            match label {
                "duplicate" => {
                    assert!(records[0]["response"].get("detail").is_none());
                    assert!(records[1]["response"]["detail"]["message"]
                        .as_str()
                        .is_some());
                }
                "not-found" | "invalid-second" => {
                    assert_eq!(records[0]["response"], records[1]["response"]);
                    assert!(records[0]["response"]["detail"]["message"]
                        .as_str()
                        .is_some());
                }
                "over-bound" => assert!(records[0]["request"]["params"]
                    .get("specification")
                    .is_none()),
                "defaults" => assert_eq!(records[0]["response"]["detail"]["failed_count"], 0),
                "defaults-partial" => {
                    assert_eq!(records[0]["response"]["detail"]["failed_count"], 1);
                    assert!(records[0]["response"]["detail"]["message"]
                        .as_str()
                        .is_some());
                }
                _ => {}
            }
            publisher.shutdown().await;
        }
        .with_subscriber(dispatch)
        .await;
    }
}

#[tokio::test]
async fn grpc_cancelled_handler_futures_record_params_and_classify_the_deadline() {
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    for deadline in [false, true] {
        let (dispatch, writer) = capture();
        let (started_tx, started_rx) = tokio::sync::oneshot::channel();
        let mut started_tx = Some(started_tx);
        let service = tower::service_fn(move |_request: axum::http::Request<Body>| {
            let started_tx = started_tx.take();
            async move {
                AccessLog::params(json!({"resource_address":"https://storage.example/source.png"}));
                let _ = started_tx.unwrap().send(());
                std::future::pending::<
                    Result<axum::http::Response<Body>, std::convert::Infallible>,
                >()
                .await
            }
        });
        let mut request = axum::http::Request::builder()
            .uri("/nvidia.omniverse.thumbnail.v1alpha.ThumbnailService/AssociateThumbnail");
        if deadline {
            request = request.header("grpc-timeout", "1n");
        }
        let future = AccessLogLayer(config())
            .layer(service)
            .oneshot(request.body(Body::empty()).unwrap());
        let task = tokio::spawn(future.with_subscriber(dispatch));
        tokio::time::timeout(Duration::from_secs(5), started_rx)
            .await
            .unwrap()
            .unwrap();
        task.abort();
        let _ = task.await;
        let records = captured(&writer);
        assert_eq!(records.len(), 1);
        assert_eq!(
            records[0]["request"]["params"]["resource_address"],
            "https://storage.example/source.png"
        );
        assert_eq!(
            records[0]["response"]["status"],
            if deadline { 4 } else { 1 }
        );
    }
}

#[tokio::test]
async fn all_operations_share_params_across_transports_and_never_record_identities() {
    use thumbnail_common::test_fixtures::mock_storage_server::unique_test_address;
    use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha as proto;
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer) = capture();
    async {
        let mut state = crate::http::tests::test_app_state();
        let mut runtime = state.runtime.clone(); runtime.access_log = config(); state.runtime = Box::leak(Box::new(runtime));
        let router = crate::http::app(state);
        let read = unique_test_address("access-parity-read");
        let target = unique_test_address("access-parity-target");
        let thumb = unique_test_address("access-parity-thumb");
        let empty_target = unique_test_address("access-parity-empty");
        let resource = |address: &str, identity: Option<String>| proto::Resource { resource_address:address.into(),resource_identity:identity };
        let manual = proto::ThumbnailSpecification { specification:Some(proto::thumbnail_specification::Specification::Manual(proto::ManualSpecification { width:64,height:64,encoding_format:proto::ImageEncodingFormat::Png as i32 })) };
        let cases = [
            ("GET",format!("/v1alpha/thumbnails?association_target_resource_address={read}"), None),
            ("POST","/v1alpha/thumbnails".into(),Some(json!({"resource_address":"","specifications":[]}))),
            ("POST","/v1alpha/associations".into(),Some(json!({"target_type":"FOLDER","thumbnail":{"resource_address":thumb,"resource_identity":format!("{thumb}?version-id=secret")},"association_target":{"resource_address":target},"specification":{"type":"MANUAL","width":64,"height":64,"encoding_format":"PNG"}}))),
            ("DELETE",format!("/v1alpha/associations?target_type=FOLDER&association_target_resource_address={empty_target}&thumbnail_resource_address={thumb}"), None),
        ];
        for (index,(method,uri,body)) in cases.into_iter().enumerate() {
            let response = router.clone().oneshot(axum::http::Request::builder().method(method).uri(uri).header("authorization","Bearer test-token").header("content-type","application/json").body(Body::from(body.map(|value|value.to_string()).unwrap_or_default())).unwrap()).await.unwrap();
            assert_eq!(response.status().as_u16(), [200,400,204,200][index]);
            let response = match index {
                0=>unary_request("GetThumbnails",proto::GetThumbnailsRequest { association_target_resource_address:read.clone(),..Default::default() },true).await,
                1=>unary_request("CreateThumbnails",proto::CreateThumbnailsRequest::default(),true).await,
                2=>unary_request("AssociateThumbnail",proto::AssociateThumbnailRequest { thumbnail:Some(resource(&thumb,Some(format!("{thumb}?version-id=secret")))),association_target:Some(resource(&target,None)),target_type:Some(proto::TargetType::Folder as i32),specification:Some(manual) },true).await,
                _=>unary_request("DisassociateThumbnail",proto::DisassociateThumbnailRequest { thumbnail:Some(resource(&thumb,None)),association_target:Some(resource(&empty_target,None)),target_type:Some(proto::TargetType::Folder as i32) },true).await,
            };
            let _ = to_bytes(Body::new(response.into_body()),usize::MAX).await.unwrap();
        }
    }.with_subscriber(dispatch).await;
    let records = captured(&writer);
    assert_eq!(records.len(), 8);
    for (index, pair) in records.chunks_exact(2).enumerate() {
        assert_eq!(pair[0]["operation"], pair[1]["operation"]);
        assert_eq!(
            pair[0]["request"]["params"], pair[1]["request"]["params"],
            "operation {index}"
        );
        if index != 2 {
            let mut grpc_detail = detail_object(pair[1]["response"].get("detail"));
            grpc_detail.remove("code");
            assert_eq!(
                detail_object(pair[0]["response"].get("detail")),
                grpc_detail,
                "operation {index}"
            );
        } else {
            assert!(pair[0]["response"].get("detail").is_none());
            assert_eq!(
                pair[1]["response"]["detail"],
                json!({"success":true,"code":"OK"})
            );
        }
    }
    let serialized = serde_json::to_string(&records).unwrap();
    assert!(!serialized.contains("resource_identity"));
    assert!(!serialized.contains("version-id"));
}

#[tokio::test]
async fn cors_preflight_and_disabled_logging_are_silent() {
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer) = capture();
    async {
        for enabled in [false, true] {
            let mut state = crate::http::tests::test_app_state();
            let mut runtime = state.runtime.clone();
            runtime.access_log = config();
            runtime.access_log.access_log_enabled = enabled;
            runtime.service.enable_cors = true;
            runtime.service.cors_allowed_origins = "https://app.example".into();
            state.runtime = Box::leak(Box::new(runtime));
            let router = crate::http::app(state);
            let response = router
                .clone()
                .oneshot(
                    axum::http::Request::builder()
                        .method("OPTIONS")
                        .uri("/v1alpha/thumbnails")
                        .header("origin", "https://app.example")
                        .header("access-control-request-method", "POST")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert!(response.status().is_success());
            if !enabled {
                let _ = router
                    .oneshot(
                        axum::http::Request::builder()
                            .uri("/v1alpha/thumbnails")
                            .body(Body::empty())
                            .unwrap(),
                    )
                    .await
                    .unwrap();
            }
        }
    }
    .with_subscriber(dispatch)
    .await;
    assert!(captured(&writer).is_empty());
}

#[derive(Clone)]
struct TestDispatchLayer(tracing::Dispatch);
#[derive(Clone)]
struct TestDispatchService<S> {
    inner: S,
    dispatch: tracing::Dispatch,
}
impl<S> Layer<S> for TestDispatchLayer {
    type Service = TestDispatchService<S>;
    fn layer(&self, inner: S) -> Self::Service {
        TestDispatchService {
            inner,
            dispatch: self.0.clone(),
        }
    }
}
impl<S, R> Service<R> for TestDispatchService<S>
where
    S: Service<R>,
{
    type Response = S::Response;
    type Error = S::Error;
    type Future = TestDispatchFuture<S::Future>;
    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.inner.poll_ready(cx)
    }
    fn call(&mut self, request: R) -> Self::Future {
        let future = tracing::dispatcher::with_default(&self.dispatch, || self.inner.call(request));
        TestDispatchFuture {
            inner: Some(Box::pin(future)),
            dispatch: self.dispatch.clone(),
        }
    }
}

// WithDispatch scopes polling but not destruction. A cancelled request drops nested
// storage spans too; Registry closes their parents through the current dispatcher.
// Keep that dispatcher installed while dropping the entire future tree.
struct TestDispatchFuture<F> {
    inner: Option<Pin<Box<F>>>,
    dispatch: tracing::Dispatch,
}
impl<F: Future> Future for TestDispatchFuture<F> {
    type Output = F::Output;
    fn poll(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Self::Output> {
        let dispatch = self.dispatch.clone();
        tracing::dispatcher::with_default(&dispatch, || {
            self.inner.as_mut().unwrap().as_mut().poll(cx)
        })
    }
}
impl<F> Drop for TestDispatchFuture<F> {
    fn drop(&mut self) {
        let inner = self.inner.take();
        tracing::dispatcher::with_default(&self.dispatch, || drop(inner));
    }
}

async fn wait_for_record_count(writer: &LogWriter, count: usize) {
    tokio::time::timeout(Duration::from_secs(5), async {
        while captured(writer).len() < count {
            tokio::task::yield_now().await;
        }
    })
    .await
    .expect("access record emitted after cancellation");
}
async fn wait_for_metadata_call(
    address: &str,
    op: thumbnail_common::test_fixtures::mock_storage_server::MetadataOp,
) {
    use thumbnail_common::test_fixtures::mock_storage_server::mock_storage;
    tokio::time::timeout(Duration::from_secs(5), async {
        while !mock_storage()
            .calls_for(address)
            .iter()
            .any(|call| call.op == op)
        {
            tokio::task::yield_now().await;
        }
    })
    .await
    .expect("handler reached the slow storage call");
}

async fn assert_original_request_span(
    writer: &LogWriter,
    exporter: &opentelemetry_sdk::trace::InMemorySpanExporter,
    trace_id: &str,
) {
    // Completion emits before its span is dropped. Wait for the exporter rather
    // than assuming the server task finished unwinding when the line appeared.
    let span = tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            let spans: Vec<_> = exporter
                .get_finished_spans()
                .unwrap()
                .into_iter()
                .filter(|span| {
                    span.span_kind == opentelemetry::trace::SpanKind::Server
                        && span.span_context.trace_id().to_string() == trace_id
                })
                .collect();
            if let Some(span) = spans.first() {
                assert_eq!(spans.len(), 1);
                break span.clone();
            }
            tokio::task::yield_now().await;
        }
    })
    .await
    .expect("original request span closes after cancellation");
    let lines: Vec<_> = structured_lines(writer)
        .into_iter()
        .filter(|line| line["type"] == "access" && line["trace_id"] == trace_id)
        .collect();
    assert_eq!(
        lines.len(),
        1,
        "one correlated record for the original request"
    );
    assert_eq!(lines[0]["span_id"], span.span_context.span_id().to_string());
}

#[tokio::test]
async fn real_grpc_dropped_calls_keep_the_original_trace_under_the_quiet_filter() {
    use thumbnail_common::test_fixtures::mock_storage_server::{
        mock_storage, unique_test_address, MetadataOp,
    };
    use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha as proto;
    use tracing::instrument::WithSubscriber as _;
    let _ = crate::http::tests::test_app_state();
    let (dispatch, writer, _provider, exporter) = traced_capture("error,server=info,access=info");
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let (stop_tx, stop_rx) = tokio::sync::oneshot::channel();
    let server = tokio::spawn(
        tonic::transport::Server::builder()
            .layer(TestDispatchLayer(dispatch.clone()))
            .layer(tonic_observability::server::trace::TonicTraceLayer::builder().build())
            .layer(AccessLogLayer(config()))
            .add_service(
                proto::thumbnail_service_server::ThumbnailServiceServer::new(
                    crate::grpc::ThumbnailServiceImpl::new(Arc::new(
                        thumbnail_common::OutboundClients::for_tests(),
                    )),
                ),
            )
            .serve_with_incoming_shutdown(
                tokio_stream::wrappers::TcpListenerStream::new(listener),
                async {
                    let _ = stop_rx.await;
                },
            )
            .with_subscriber(dispatch),
    );
    let client = proto::thumbnail_service_client::ThumbnailServiceClient::connect(endpoint.clone())
        .await
        .unwrap();
    // Precise boundaries are covered with a paused clock. Give loaded runners
    // enough time to reach the storage call in this real transport test.
    for (index, timeout) in [Some("1S"), None, Some("60S")].into_iter().enumerate() {
        let deadline = index == 0;
        let trace_id = format!("{:032x}", index + 1);
        let traceparent = format!("00-{trace_id}-1234567890abcdef-01");
        let target = unique_test_address("access-network-timeout");
        let thumb = unique_test_address("access-network-thumb");
        mock_storage().stall_metadata(MetadataOp::Update, &target);
        let mut request = tonic::Request::new(proto::AssociateThumbnailRequest {
            thumbnail: Some(proto::Resource {
                resource_address: thumb,
                resource_identity: Some("thumbnail-id".into()),
            }),
            association_target: Some(proto::Resource {
                resource_address: target.clone(),
                resource_identity: None,
            }),
            target_type: Some(proto::TargetType::Folder as i32),
            specification: Some(proto::ThumbnailSpecification {
                specification: Some(proto::thumbnail_specification::Specification::Manual(
                    proto::ManualSpecification {
                        width: 64,
                        height: 64,
                        encoding_format: proto::ImageEncodingFormat::Png as i32,
                    },
                )),
            }),
        });
        request
            .metadata_mut()
            .insert("authorization", "Bearer test-token".parse().unwrap());
        request
            .metadata_mut()
            .insert("traceparent", traceparent.parse().unwrap());
        if let Some(timeout) = timeout {
            request
                .metadata_mut()
                .insert("grpc-timeout", timeout.parse().unwrap());
        }
        if deadline {
            // Send grpc-timeout on the wire without a competing client-side timer.
            // This specifically exercises Tonic's outer server timeout dropping
            // the handler, rather than a client RST arriving just before it.
            use prost::Message as _;
            let message = request.get_ref();
            let mut bytes = vec![0];
            bytes.extend_from_slice(&(message.encoded_len() as u32).to_be_bytes());
            bytes.extend(message.encode_to_vec());
            let endpoint = endpoint.clone();
            let task = tokio::spawn(async move {
                reqwest::Client::builder().http2_prior_knowledge().build().unwrap()
                    .post(format!("{endpoint}/nvidia.omniverse.thumbnail.v1alpha.ThumbnailService/AssociateThumbnail"))
                    .header("content-type", "application/grpc")
                    .header("authorization", "Bearer test-token")
                    .header("grpc-timeout", timeout.unwrap())
                    .header("traceparent", traceparent)
                    .body(bytes).send().await.unwrap()
            });
            wait_for_metadata_call(&target, MetadataOp::Update).await;
            let response = task.await.unwrap();
            assert!(response.status().is_success());
            // Decode the actual wire response with the same status parser the
            // tonic client uses. Access logging classifies the drop separately.
            let status = tonic::Status::from_header_map(response.headers())
                .expect("tonic's outer timeout returns a trailers-only status");
            assert_eq!(status.code(), tonic::Code::Cancelled);
            assert_eq!(status.message(), "Timeout expired");
            let _ = response.bytes().await.unwrap();
        } else {
            let mut client = client.clone();
            let task = tokio::spawn(async move { client.associate_thumbnail(request).await });
            wait_for_metadata_call(&target, MetadataOp::Update).await;
            task.abort();
            let _ = task.await;
        }
        wait_for_record_count(&writer, index + 1).await;
        let records = captured(&writer);
        assert_eq!(records.len(), index + 1);
        assert_eq!(
            records[index]["response"]["status"],
            if deadline { 4 } else { 1 }
        );
        assert_eq!(
            records[index]["response"]["detail"]["code"],
            if deadline {
                "DEADLINE_EXCEEDED"
            } else {
                "CANCELLED"
            }
        );
        assert_eq!(
            records[index]["request"]["params"]["association_target"]["resource_address"],
            target
        );
        assert_original_request_span(&writer, &exporter, &trace_id).await;
    }
    drop(client);
    let _ = stop_tx.send(());
    tokio::time::timeout(Duration::from_secs(5), server)
        .await
        .unwrap()
        .unwrap()
        .unwrap();
}

#[tokio::test]
async fn real_rest_disconnect_keeps_the_original_trace_under_the_quiet_filter() {
    use thumbnail_common::test_fixtures::mock_storage_server::{
        mock_storage, unique_test_address, MetadataOp,
    };
    use tracing::instrument::WithSubscriber as _;
    let mut state = crate::http::tests::test_app_state();
    let mut runtime = state.runtime.clone();
    runtime.access_log = config();
    state.runtime = Box::leak(Box::new(runtime));
    let (dispatch, writer, _provider, exporter) = traced_capture("error,server=info,access=info");
    const TRACE_ID: &str = "0123456789abcdef0123456789abcdef";
    let target = unique_test_address("access-http-disconnect");
    mock_storage().stall_metadata(MetadataOp::Query, &target);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let router = crate::http::app(state).layer(TestDispatchLayer(dispatch.clone()));
    let server = tokio::spawn(
        async move {
            axum::serve(listener, router).await.unwrap();
        }
        .with_subscriber(dispatch.clone()),
    );
    let source = target.clone();
    let client = tokio::spawn(async move {
        reqwest::Client::new()
            .get(format!("{endpoint}/v1alpha/thumbnails"))
            .query(&[("association_target_resource_address", source)])
            .bearer_auth("test-token")
            .header("traceparent", format!("00-{TRACE_ID}-1234567890abcdef-01"))
            .send()
            .await
    });
    wait_for_metadata_call(&target, MetadataOp::Query).await;
    client.abort();
    let _ = client.await;
    wait_for_record_count(&writer, 1).await;
    assert_eq!(captured(&writer)[0]["response"]["status"], 499);
    assert_eq!(
        captured(&writer)[0]["request"]["params"]["association_target_resource_address"],
        target
    );
    assert_original_request_span(&writer, &exporter, TRACE_ID).await;
    server.abort();
    let _ = server.await;
    assert_eq!(captured(&writer).len(), 1);
}

#[tokio::test]
async fn panicking_rest_handler_emits_once_with_params() {
    use futures::FutureExt as _;
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer) = capture();
    async {
        let router = axum::Router::new()
            .route(
                "/v1alpha/thumbnails",
                axum::routing::get(|| async {
                    AccessLog::params(
                        json!({"resource_address":"https://storage.example/panic-source.png"}),
                    );
                    panic!("injected handler panic");
                    #[allow(unreachable_code)]
                    "unreachable"
                }),
            )
            .layer(axum::middleware::from_fn_with_state(
                config(),
                rest_middleware,
            ));
        let result = std::panic::AssertUnwindSafe(
            router.oneshot(
                axum::http::Request::builder()
                    .uri("/v1alpha/thumbnails")
                    .body(Body::empty())
                    .unwrap(),
            ),
        )
        .catch_unwind()
        .await;
        assert!(result.is_err());
    }
    .with_subscriber(dispatch)
    .await;
    let records = captured(&writer);
    assert_eq!(records.len(), 1);
    assert_eq!(records[0]["response"]["status"], 500);
    assert_eq!(
        records[0]["request"]["params"]["resource_address"],
        "https://storage.example/panic-source.png"
    );
}
#[tokio::test]
async fn storage_denials_and_targeted_disassociation_failures_keep_counts_and_messages() {
    use thumbnail_common::test_fixtures::mock_storage_server::{
        mock_storage, unique_test_address, MetadataOp,
    };
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer) = capture();
    let forbidden = unique_test_address("access-forbidden");
    let forbidden_message = async {
        let mut state=crate::http::tests::test_app_state();
        let mut runtime=state.runtime.clone();runtime.access_log=config();state.runtime=Box::leak(Box::new(runtime));
        let router=crate::http::app(state);
        mock_storage().fail(MetadataOp::Query,&forbidden,None,tonic::Code::PermissionDenied);
        let response=router.clone().oneshot(axum::http::Request::builder().uri(format!("/v1alpha/thumbnails?association_target_resource_address={forbidden}")).header("authorization","Bearer test-token").body(Body::empty()).unwrap()).await.unwrap();
        assert_eq!(response.status(),403);
        let response_body=to_bytes(response.into_body(),usize::MAX).await.unwrap();
        let forbidden_message=serde_json::from_slice::<Value>(&response_body).unwrap()["error_message"].clone();
        let target=unique_test_address("access-delete-failure");
        let thumb=unique_test_address("access-delete-thumb");
        let body=json!({"target_type":"FOLDER","thumbnail":{"resource_address":thumb,"resource_identity":"thumb-id"},"association_target":{"resource_address":target},"specification":{"type":"MANUAL","width":64,"height":64,"encoding_format":"PNG"}});
        let response=router.clone().oneshot(axum::http::Request::builder().method("POST").uri("/v1alpha/associations").header("authorization","Bearer test-token").header("content-type","application/json").body(Body::from(body.to_string())).unwrap()).await.unwrap();
        assert_eq!(response.status(),204);
        mock_storage().fail(MetadataOp::Delete,&target,None,tonic::Code::Internal);
        let response=router.oneshot(axum::http::Request::builder().method("DELETE").uri(format!("/v1alpha/associations?target_type=FOLDER&association_target_resource_address={target}&thumbnail_resource_address={thumb}")).header("authorization","Bearer test-token").body(Body::empty()).unwrap()).await.unwrap();
        assert_eq!(response.status(),502);
        forbidden_message
    }.with_subscriber(dispatch).await;
    let records = captured(&writer);
    assert_eq!(records.len(), 3);
    assert_eq!(records[0]["operation"], "getThumbnails");
    assert_eq!(records[0]["response"]["status"], 403);
    assert_eq!(
        records[0]["request"]["params"],
        json!({"association_target_resource_address": forbidden})
    );
    assert_eq!(
        records[0]["response"]["detail"]["message"],
        forbidden_message
    );
    assert_eq!(records[2]["response"]["detail"]["removed_count"], 0);
    assert_eq!(records[2]["response"]["detail"]["failed_count"], 1);
    let message = records[2]["response"]["detail"]["message"]
        .as_str()
        .unwrap();
    assert!(
        !message.starts_with('{'),
        "response body was captured instead of the failure message"
    );
}

#[tokio::test]
async fn grpc_in_band_association_failure_keeps_ok_status_and_failure_detail() {
    use thumbnail_common::test_fixtures::mock_storage_server::{
        mock_storage, unique_test_address, MetadataOp,
    };
    use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha as proto;
    use tracing::instrument::WithSubscriber as _;
    let _ = crate::http::tests::test_app_state();
    let target = format!(
        "{}?sig=secret",
        unique_test_address("access-in-band-failure")
    );
    mock_storage().fail(MetadataOp::Update, &target, None, tonic::Code::Internal);
    let (dispatch, writer) = capture();
    async {
        let response = unary_request(
            "AssociateThumbnail",
            proto::AssociateThumbnailRequest {
                thumbnail: Some(proto::Resource {
                    resource_address: unique_test_address("access-in-band-thumb"),
                    resource_identity: Some("thumb-id".into()),
                }),
                association_target: Some(proto::Resource {
                    resource_address: target,
                    resource_identity: None,
                }),
                target_type: Some(proto::TargetType::Folder as i32),
                specification: Some(proto::ThumbnailSpecification {
                    specification: Some(proto::thumbnail_specification::Specification::Manual(
                        proto::ManualSpecification {
                            width: 64,
                            height: 64,
                            encoding_format: proto::ImageEncodingFormat::Png as i32,
                        },
                    )),
                }),
            },
            true,
        )
        .await;
        let _ = to_bytes(Body::new(response.into_body()), usize::MAX)
            .await
            .unwrap();
    }
    .with_subscriber(dispatch)
    .await;
    let records = captured(&writer);
    assert_eq!(records.len(), 1);
    assert_eq!(records[0]["response"]["status"], 0);
    assert_eq!(records[0]["response"]["detail"]["code"], "OK");
    assert_eq!(records[0]["response"]["detail"]["success"], false);
    assert!(records[0]["response"]["detail"]["failure_kind"]
        .as_str()
        .is_some());
    assert!(records[0]["response"]["detail"]["message"]
        .as_str()
        .is_some());
    assert!(!serde_json::to_string(&records)
        .unwrap()
        .contains("sig=secret"));
}

#[tokio::test]
async fn grpc_infrastructure_paths_are_silent_even_on_errors() {
    use tower::ServiceExt as _;
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer) = capture();
    let unknown_paths = [
        "/nvidia.omniverse.unknown.v1alpha.UnknownService/GetThumbnails",
        "/nvidia.omniverse.thumbnail.v2alpha.ThumbnailService/GetThumbnails",
    ];
    async {
        for path in [
            "/grpc.health.v1.Health/Check",
            "/grpc.reflection.v1.ServerReflection/ServerReflectionInfo",
            "/grpc.reflection.v1alpha.ServerReflection/ServerReflectionInfo",
            "/nvidia.omniverse.discovery.capabilities.v2alpha.CapabilitiesService/GetCapabilities",
        ]
        .into_iter()
        .chain(unknown_paths)
        {
            let inner = tower::service_fn(|_| async {
                Ok::<_, std::convert::Infallible>(
                    axum::http::Response::builder()
                        .header("grpc-status", "12")
                        .body(Body::empty())
                        .unwrap(),
                )
            });
            let response = AccessLogLayer(config())
                .layer(inner)
                .oneshot(
                    axum::http::Request::builder()
                        .uri(path)
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            drop(response);
        }
    }
    .with_subscriber(dispatch)
    .await;
    let records = captured(&writer);
    assert_eq!(records.len(), unknown_paths.len());
    for (record, path) in records.iter().zip(unknown_paths) {
        assert_eq!(record["transport"], "gRPC");
        assert_eq!(record["endpoint"], path);
        assert_eq!(record["response"]["status"], 12);
        assert_eq!(record["response"]["detail"]["code"], "UNIMPLEMENTED");
        assert!(record.get("operation").is_none());
        assert!(record.get("request").is_none());
    }
}

#[tokio::test]
async fn error_messages_cannot_reintroduce_signed_addresses_or_resource_identities() {
    let mut guard = completion(false);
    guard.emitted = true;
    COLLECTOR.scope(guard.state.clone(),async {
        AccessLog::params(json!({"thumbnail":{"resource_address":"https://example.com/a?sig=secret","resource_identity":"https://example.com/a?sig=secret&version-id=private"}}));
        AccessLog::fail("write failed for https://example.com/a?sig=secret&version-id=private at https://example.com/a?sig=secret");
    }).await;
    let records = serde_json::to_string(&guard.records(500, None)).unwrap();
    assert!(!records.contains("sig=secret"));
    assert!(!records.contains("version-id"));
}

#[test]
fn rejected_grpc_specifications_keep_known_fields_and_invalid_enum_values() {
    use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha as proto;
    let value = AccessLog::proto_specification(&proto::ThumbnailSpecification {
        specification: Some(proto::thumbnail_specification::Specification::ImageToImage(
            proto::ImageToImageSpecification {
                encoding_format: 999,
                width: 0,
                height: 4,
                ..Default::default()
            },
        )),
    });
    assert_eq!(value["image_to_image"]["encoding_format"], 999);
    assert_eq!(value["image_to_image"]["transform_type"], "UNSPECIFIED");
    assert_eq!(value["image_to_image"]["width"], 0);
    let value = AccessLog::proto_specification(&proto::ThumbnailSpecification {
        specification: Some(proto::thumbnail_specification::Specification::Manual(
            proto::ManualSpecification {
                width: 32,
                height: 16,
                encoding_format: proto::ImageEncodingFormat::Png as i32,
            },
        )),
    });
    assert_eq!(
        value,
        json!({"manual":{"width":32,"height":16,"encoding_format":"PNG"}})
    );
}

#[test]
fn grpc_future_dropped_before_first_poll_still_emits_once() {
    let (dispatch, writer) = capture();
    tracing::dispatcher::with_default(&dispatch, || {
        let inner = tower::service_fn(|_request: axum::http::Request<Body>| async {
            Ok::<_, std::convert::Infallible>(axum::http::Response::new(Body::empty()))
        });
        let mut service = AccessLogLayer(config()).layer(inner);
        let future = service.call(
            axum::http::Request::builder()
                .uri("/nvidia.omniverse.thumbnail.v1alpha.ThumbnailService/GetThumbnails")
                .body(Body::empty())
                .unwrap(),
        );
        drop(future);
    });
    let records = captured(&writer);
    assert_eq!(records.len(), 1);
    assert_eq!(records[0]["response"]["detail"]["code"], "CANCELLED");
}

#[tokio::test(start_paused = true)]
async fn grpc_delayed_first_poll_keeps_the_call_deadline_and_exact_expiry_boundary() {
    use tracing::instrument::WithSubscriber as _;
    // The access layer must classify against Service::call time, even when the
    // future does not get its first poll until the outer deadline has expired.
    for (elapsed, expected) in [
        (Duration::from_millis(100) - Duration::from_nanos(1), 1),
        (Duration::from_millis(100), 4),
        (Duration::from_millis(200), 4),
    ] {
        let (dispatch, writer) = capture();
        async {
            let inner = tower::service_fn(|_request: axum::http::Request<Body>| async {
                AccessLog::params(
                    json!({"resource_address": "https://storage.example/delayed-poll-source.png"}),
                );
                std::future::pending::<
                    Result<axum::http::Response<Body>, std::convert::Infallible>,
                >()
                .await
            });
            let mut service = AccessLogLayer(config()).layer(inner);
            let mut future = service.call(
                axum::http::Request::builder()
                    .uri("/nvidia.omniverse.thumbnail.v1alpha.ThumbnailService/GetThumbnails")
                    .header("grpc-timeout", "100m")
                    .body(Body::empty())
                    .unwrap(),
            );
            tokio::time::advance(elapsed).await;
            assert!(futures::poll!(&mut future).is_pending());
            drop(future);
        }
        .with_subscriber(dispatch)
        .await;
        let records = captured(&writer);
        assert_eq!(records.len(), 1);
        assert_eq!(records[0]["response"]["status"], expected);
        assert_eq!(
            records[0]["request"]["params"]["resource_address"],
            "https://storage.example/delayed-poll-source.png"
        );
    }
}

#[tokio::test(start_paused = true)]
async fn grpc_cancellation_well_before_a_long_deadline_remains_cancelled() {
    use tracing::instrument::WithSubscriber as _;
    let (dispatch, writer) = capture();
    async {
        let inner = tower::service_fn(|_request: axum::http::Request<Body>| async {
            AccessLog::params(json!({"resource_address": "https://storage.example/early-cancellation-source.png"}));
            std::future::pending::<Result<axum::http::Response<Body>, std::convert::Infallible>>()
                .await
        });
        let mut service = AccessLogLayer(config()).layer(inner);
        let mut future = service.call(
            axum::http::Request::builder()
                .uri("/nvidia.omniverse.thumbnail.v1alpha.ThumbnailService/GetThumbnails")
                .header("grpc-timeout", "60S")
                .body(Body::empty())
                .unwrap(),
        );
        assert!(futures::poll!(&mut future).is_pending());
        tokio::time::advance(Duration::from_secs(1)).await;
        drop(future);
    }
    .with_subscriber(dispatch)
    .await;
    let records = captured(&writer);
    assert_eq!(records.len(), 1);
    assert_eq!(records[0]["response"]["status"], 1);
    assert_eq!(records[0]["response"]["detail"]["code"], "CANCELLED");
    assert_eq!(
        records[0]["request"]["params"]["resource_address"],
        "https://storage.example/early-cancellation-source.png"
    );
}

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
use prost::Message as _;
use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha as proto;
use tower::ServiceExt as _;
use tracing::instrument::WithSubscriber as _;

async fn rest_post(
    mut state: crate::http::AppState,
    uri: &str,
    body: Value,
    access: AccessLogArgs,
    headers: HeaderMap,
) -> Response {
    let mut runtime = state.runtime.clone();
    runtime.access_log = access;
    state.runtime = Box::leak(Box::new(runtime));
    let mut request = axum::http::Request::builder()
        .method("POST")
        .uri(uri)
        .header("authorization", "Bearer test-token")
        .header("content-type", "application/json")
        .body(Body::from(body.to_string()))
        .unwrap();
    request.headers_mut().extend(headers);
    crate::http::app(state).oneshot(request).await.unwrap()
}

async fn grpc_request<M: prost::Message>(
    method: &str,
    message: M,
    access: AccessLogArgs,
    headers: HeaderMap,
) -> axum::http::Response<AccessBody<tonic::body::Body>> {
    use proto::thumbnail_service_server::ThumbnailServiceServer;
    let _ = crate::http::tests::test_app_state();
    let mut bytes = vec![0];
    bytes.extend_from_slice(&(message.encoded_len() as u32).to_be_bytes());
    bytes.extend(message.encode_to_vec());
    let mut request = axum::http::Request::builder()
        .method("POST")
        .uri(format!(
            "/nvidia.omniverse.thumbnail.v1alpha.ThumbnailService/{method}"
        ))
        .header("authorization", "Bearer test-token")
        .header("content-type", "application/grpc")
        .body(Body::from(bytes))
        .unwrap();
    request.headers_mut().extend(headers);
    AccessLogLayer(access)
        .layer(ThumbnailServiceServer::new(
            crate::grpc::ThumbnailServiceImpl::new(Arc::new(
                thumbnail_common::OutboundClients::for_tests(),
            )),
        ))
        .oneshot(request)
        .await
        .unwrap()
}

#[tokio::test]
async fn oversized_storage_stat_error_reaches_the_caller_and_is_omitted_from_each_access_record() {
    let upstream_message = format!("{}-upstream-end", "s".repeat(5000));
    let state = crate::http::tests::create_thumbnails_tests::state_with_stat_error(
        tonic::Status::internal(&upstream_message),
    )
    .await;
    let request = json!({
        "resource_address": "https://storage.example/large-error.png",
        "specifications": vec![json!({"image_to_image":{
            "width": 64, "height": 64, "encoding_format":"PNG"
        }}); 3]
    });
    let (dispatch, writer) = capture();
    async {
        let mut expected = None;
        for enabled in [false, true] {
            let mut access = config();
            access.access_log_enabled = enabled;
            let response = rest_post(
                state.clone(),
                "/v1alpha/thumbnails",
                request.clone(),
                access,
                HeaderMap::new(),
            )
            .await;
            assert_eq!(response.status(), StatusCode::BAD_GATEWAY);
            let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
            let json: Value = serde_json::from_slice(&body).unwrap();
            assert!(json["error_message"]
                .as_str()
                .unwrap()
                .contains(&upstream_message));
            if enabled {
                assert_eq!(Some(body), expected);
            } else {
                expected = Some(body);
                assert!(captured(&writer).is_empty());
            }
        }
    }
    .with_subscriber(dispatch)
    .await;
    let records = captured(&writer);
    assert_eq!(records.len(), 3);
    for (index, record) in records.iter().enumerate() {
        assert_eq!(record["request"]["index"], index);
        assert_eq!(
            record["response"]["detail"]["message"],
            "[error message too long]"
        );
    }
}

#[test]
fn whole_call_error_limit_counts_unicode_characters_and_omits_oversized_messages_whole() {
    let mut guard = completion(false);
    guard.emitted = true;
    let at_limit = "🦀".repeat(4096);
    for (message, expected) in [
        (at_limit.clone(), at_limit.as_str()),
        (format!("{at_limit}x"), "[error message too long]"),
    ] {
        COLLECTOR.sync_scope(guard.state.clone(), || AccessLog::fail(&message));
        assert_eq!(
            guard.records(502, None)[0]["response"]["detail"]["message"],
            expected
        );
    }

    // Even a diagnostic that would shrink to one placeholder must respect
    // the raw input byte budget before replacement.
    let prefix = "https://s.example/a?sig=";
    let at_limit = format!("{prefix}{}", "s".repeat(16 * 1024 - prefix.len()));
    for (raw, expected) in [
        (at_limit.clone(), "[resource address too long]"),
        (format!("{at_limit}s"), "[error message too long]"),
    ] {
        COLLECTOR.sync_scope(guard.state.clone(), || {
            AccessLog::params(json!({"resource_address":raw}));
            AccessLog::fail(&raw);
        });
        assert_eq!(
            guard.records(502, None)[0]["response"]["detail"]["message"],
            expected
        );
    }
}

#[test]
fn whole_call_errors_with_crossing_sensitive_values_hide_both_fragments() {
    for (address, identity, message) in [
        (
            "https://s.example/file?sig=PRIVATE",
            "at https",
            "at https://s.example/file?sig=PRIVATE",
        ),
        (
            "https://x.io/?s=PIN",
            "Failed to associate thumbnail: storage cannot read https",
            "Failed to associate thumbnail: storage cannot read https://x.io/?s=PIN",
        ),
    ] {
        let mut guard = completion(false);
        guard.emitted = true;
        COLLECTOR.sync_scope(guard.state.clone(), || {
            AccessLog::params(json!({"resource_address":address, "resource_identity":identity}));
            AccessLog::fail(message);
        });
        assert_eq!(
            guard.records(500, None)[0]["response"]["detail"]["message"],
            "[error message redacted]"
        );
    }

    let signed = "https://s.example/private-id?sig=signed-token";
    let mut guard = completion(false);
    guard.emitted = true;
    COLLECTOR.sync_scope(guard.state.clone(), || {
        AccessLog::params(json!({"resource_address": signed, "resource_identity": "private-id"}));
        AccessLog::fail(format!("failed to read {signed}"));
    });
    assert_eq!(
        guard.records(500, None)[0]["response"]["detail"]["message"],
        "failed to read https://s.example/[resource identity omitted]"
    );
}

#[tokio::test]
async fn rest_error_stream_is_polled_only_by_the_caller_and_propagates_body_errors() {
    use axum::body::Bytes;
    use futures::StreamExt as _;
    use std::sync::atomic::{AtomicBool, Ordering};

    let polled = Arc::new(AtomicBool::new(false));
    let stream_polled = polled.clone();
    let router = axum::Router::new()
        .route(
            "/v1alpha/thumbnails",
            axum::routing::post(move || async move {
                AccessLog::params(json!({"resource_address":"https://storage.example/a.png"}));
                let stream = futures::stream::iter([
                    Ok(Bytes::from_static(b"first")),
                    Ok(Bytes::from_static(b"second")),
                    Err(std::io::Error::other("upstream body failed")),
                ])
                .inspect(move |_| {
                    stream_polled.store(true, Ordering::SeqCst);
                });
                (StatusCode::BAD_GATEWAY, Body::from_stream(stream))
            }),
        )
        .layer(axum::middleware::from_fn_with_state(
            config(),
            rest_middleware,
        ));
    let (dispatch, writer) = capture();
    let response = router
        .oneshot(
            Request::post("/v1alpha/thumbnails")
                .body(Body::empty())
                .unwrap(),
        )
        .with_subscriber(dispatch)
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::BAD_GATEWAY);
    assert!(
        !polled.load(Ordering::SeqCst),
        "the logger polled the response body"
    );
    let records = captured(&writer);
    assert_eq!(records.len(), 1);
    assert_eq!(
        records[0]["response"]["detail"]["message"],
        "Request rejected: HTTP 502"
    );
    let mut data = response.into_body().into_data_stream();
    assert_eq!(data.next().await.unwrap().unwrap(), "first");
    assert_eq!(data.next().await.unwrap().unwrap(), "second");
    assert_eq!(
        data.next().await.unwrap().unwrap_err().to_string(),
        "upstream body failed"
    );
}

#[tokio::test]
async fn real_association_rollback_errors_redact_canonical_and_trimmed_addresses() {
    use thumbnail_common::test_fixtures::mock_storage_server::{
        mock_storage, unique_test_address, MetadataOp,
    };
    let _ = crate::http::tests::test_app_state();
    for grpc in [false, true] {
        for canonicalized_path in [false, true] {
            let target_base = unique_test_address("access-review-rollback-target");
            let credential_target =
                target_base.replacen("https://", "https://private-user:private-password@", 1);
            let (raw_target, safe_target) = if canonicalized_path {
                (
                    format!("{credential_target}/my é [x]|image.png?sig=private-signature#private-fragment"),
                    format!("{target_base}/my%20%C3%A9%20[x]|image.png"),
                )
            } else {
                (
                    format!(" \t{credential_target}?sig=private-signature#private-fragment \t"),
                    target_base,
                )
            };
            let canonical = thumbnail_common::canonicalize_resource_address(&raw_target);
            assert_ne!(canonical, raw_target);
            if canonicalized_path {
                for encoded in ["%20", "%C3%A9", "%5B", "%5D", "%7C"] {
                    assert!(canonical.contains(encoded), "{canonical}");
                }
            } else {
                assert_eq!(canonical, raw_target.trim());
            }
            let thumbnail = unique_test_address("access-review-rollback-thumbnail");
            // Fail the second write and its compensation. The real business error
            // then names the canonical target; the mock's fixed error alone does not.
            mock_storage().fail(MetadataOp::Update, &thumbnail, None, tonic::Code::Internal);
            mock_storage().fail(MetadataOp::Delete, &canonical, None, tonic::Code::Internal);
            let (dispatch, writer) = capture();
            async {
                let mut without_logging = None;
                for enabled in [false, true] {
                    // Failed deletion leaves the target entry behind. Both logging
                    // modes must start empty so they exercise the same rollback path.
                    mock_storage().clear_metadata(&canonical);
                    let mut access = config();
                    access.access_log_enabled = enabled;
                    let (status, body, message) = if grpc {
                        let response = grpc_request(
                            "AssociateThumbnail",
                            proto::AssociateThumbnailRequest {
                                thumbnail: Some(proto::Resource {
                                    resource_address: thumbnail.clone(),
                                    resource_identity: Some("private-thumbnail-identity".into()),
                                }),
                                association_target: Some(proto::Resource {
                                    resource_address: raw_target.clone(),
                                    resource_identity: None,
                                }),
                                target_type: Some(proto::TargetType::Folder as i32),
                                specification: Some(proto::ThumbnailSpecification {
                                    specification: Some(
                                        proto::thumbnail_specification::Specification::Manual(
                                            proto::ManualSpecification {
                                                width: 64,
                                                height: 64,
                                                encoding_format: proto::ImageEncodingFormat::Png as i32,
                                            },
                                        ),
                                    ),
                                }),
                            },
                            access,
                            HeaderMap::new(),
                        )
                        .await;
                        let status = response.status();
                        let body = to_bytes(Body::new(response.into_body()), usize::MAX)
                            .await
                            .unwrap();
                        assert_eq!(body[0], 0, "uncompressed gRPC response");
                        let response = proto::AssociateThumbnailResponse::decode(&body[5..]).unwrap();
                        assert!(!response.success);
                        (status, body, response.error_message.unwrap())
                    } else {
                        let response = rest_post(
                            crate::http::tests::test_app_state(),
                            "/v1alpha/associations",
                            json!({
                                "thumbnail": {"resource_address": thumbnail, "resource_identity": "private-thumbnail-identity"},
                                "association_target": {"resource_address": raw_target},
                                "target_type": "FOLDER",
                                "specification": {"type": "MANUAL", "width": 64, "height": 64, "encoding_format": "PNG"}
                            }),
                            access,
                            HeaderMap::new(),
                        )
                        .await;
                        let status = response.status();
                        let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
                        let response: Value = serde_json::from_slice(&body).unwrap();
                        (status, body, response["error_message"].as_str().unwrap().to_owned())
                    };
                    assert_eq!(status.as_u16(), if grpc { 200 } else { 500 });
                    assert!(message.contains("could not be rolled back"), "{message}");
                    assert!(message.contains(&canonical), "the caller must really receive the transformed address: {message}");
                    if enabled {
                        assert_eq!(Some((status, body)), without_logging);
                    } else {
                        without_logging = Some((status, body));
                        assert!(captured(&writer).is_empty());
                    }
                }
            }
            .with_subscriber(dispatch)
            .await;
            let records = captured(&writer);
            assert_eq!(records.len(), 1);
            assert_eq!(records[0]["response"]["status"], if grpc { 0 } else { 500 });
            assert_eq!(
                records[0]["request"]["params"]["association_target"]["resource_address"],
                safe_target
            );
            let message = records[0]["response"]["detail"]["message"]
                .as_str()
                .unwrap();
            assert!(message.contains("could not be rolled back"));
            assert!(message.contains(&safe_target));
            let output = String::from_utf8(writer.0.lock().unwrap().clone()).unwrap();
            assert!(output.contains("Failed to associate thumbnail"));
            for secret in [
                "private-user",
                "private-password",
                "private-signature",
                "private-fragment",
                "private-thumbnail-identity",
            ] {
                assert!(
                    !output.contains(secret),
                    "association diagnostics leaked {secret}"
                );
            }
        }
    }
}

#[tokio::test]
async fn unsupported_grpc_encoding_keeps_the_wire_error_and_logs_only_the_category() {
    const ENCODING: &str =
        "https://private-user:private-password@storage.example/source?sig=private-encoding-token";
    let (dispatch, writer) = capture();
    async {
        let mut without_logging = None;
        for enabled in [false, true] {
            let mut access = config();
            access.access_log_enabled = enabled;
            let mut headers = HeaderMap::new();
            headers.insert("grpc-encoding", ENCODING.parse().unwrap());
            let response = grpc_request(
                "GetThumbnails",
                proto::GetThumbnailsRequest::default(),
                access,
                headers,
            )
            .await;
            let status = tonic::Status::from_header_map(response.headers()).unwrap();
            assert_eq!(status.code(), tonic::Code::Unimplemented);
            assert_eq!(
                status.message(),
                format!("Content is compressed with `{ENCODING}` which isn't supported")
            );
            let status = response.status();
            let headers = response.headers().clone();
            let bytes = to_bytes(Body::new(response.into_body()), usize::MAX)
                .await
                .unwrap();
            if enabled {
                assert_eq!(Some((status, headers, bytes)), without_logging);
            } else {
                without_logging = Some((status, headers, bytes));
                assert!(captured(&writer).is_empty());
            }
        }
    }
    .with_subscriber(dispatch)
    .await;
    let records = captured(&writer);
    assert_eq!(records.len(), 1);
    assert!(records[0].get("request").is_none());
    assert_eq!(
        records[0]["response"],
        json!({
            "status": 12,
            "detail": {"code": "UNIMPLEMENTED", "message": "Request rejected: UNIMPLEMENTED"}
        })
    );
    let output = serde_json::to_string(&records).unwrap();
    for secret in [
        "private-user",
        "private-password",
        "private-encoding-token",
        "storage.example",
    ] {
        assert!(!output.contains(secret), "{output}");
    }
}

#[test]
fn resource_address_limits_cover_raw_unicode_and_percent_encoded_output() {
    const PREFIX: &str = "https://storage.example/";
    let exact_ascii = format!("{PREFIX}{}", "a".repeat(2048 - PREFIX.len()));
    let unicode_count = (2048 - PREFIX.len()) / 6;
    let unicode_tail = "a".repeat(2048 - PREFIX.len() - unicode_count * 6);
    let exact_unicode = format!("{PREFIX}{}{unicode_tail}", "é".repeat(unicode_count));
    let encoded_unicode = format!("{PREFIX}{}{unicode_tail}", "%C3%A9".repeat(unicode_count));
    assert_eq!(encoded_unicode.len(), 2048);
    let unicode_credentials = format!("https://{}@storage.example/source.png", "🦀".repeat(600));
    assert!(unicode_credentials.len() > 2048);
    assert!(unicode_credentials.chars().count() < 2048);
    let padded = " \thttps://private-user:private-password@storage.example/my é.png?sig=private-signature#private-fragment \t";
    assert_ne!(padded, padded.trim());
    assert_ne!(
        padded.trim(),
        thumbnail_common::canonicalize_resource_address(padded)
    );
    for (raw, expected) in [
        (exact_ascii.clone(), exact_ascii.clone()),
        (
            format!("{exact_ascii}a"),
            "[resource address too long]".into(),
        ),
        (exact_unicode.clone(), encoded_unicode),
        (
            format!("{exact_unicode}a"),
            "[resource address too long]".into(),
        ),
        (
            format!("{PREFIX}?sig={}", "s".repeat(2048)),
            "[resource address too long]".into(),
        ),
        (unicode_credentials, format!("{PREFIX}source.png")),
        (padded.to_owned(), format!("{PREFIX}my%20%C3%A9.png")),
    ] {
        for grpc in [false, true] {
            for echoed in [
                raw.clone(),
                raw.trim().to_owned(),
                thumbnail_common::canonicalize_resource_address(&raw),
            ] {
                let mut guard = completion(grpc);
                guard.emitted = true;
                COLLECTOR.sync_scope(guard.state.clone(), || {
                    AccessLog::params(json!({"resource_address": raw}));
                    AccessLog::fail(format!("failed to read {echoed}"));
                });
                let records = guard.records(if grpc { 3 } else { 400 }, None);
                assert_eq!(
                    records[0]["request"]["params"]["resource_address"],
                    expected
                );
                assert_eq!(
                    records[0]["response"]["detail"]["message"],
                    format!("failed to read {expected}")
                );
                assert!(expected.chars().count() <= 2048);
            }
        }
    }
}

#[test]
fn copied_header_values_preserve_the_limit_and_replace_oversized_values() {
    let mut access = config();
    access.access_log_headers = r#"{"caller":"x-caller"}"#.into();
    for length in [2048, 2049] {
        let value = "h".repeat(length);
        let mut headers = HeaderMap::new();
        headers.insert("x-caller", value.parse().unwrap());
        for grpc in [false, true] {
            let mut guard = Completion::new(grpc, "/method".into(), None, &headers, &access);
            guard.emitted = true;
            let records = guard.records(if grpc { 0 } else { 200 }, None);
            assert_eq!(
                records[0]["caller"],
                if length == 2048 {
                    value.as_str()
                } else {
                    "[header value too long]"
                }
            );
        }
    }
}

#[tokio::test]
async fn near_body_limit_rejected_batch_has_bounded_access_output_on_both_transports() {
    // Keep the raw, trimmed, and canonical redaction patterns distinct. Each is
    // much larger than the validation error, so searching all three per record
    // would amplify this near-body-limit input across the whole rejected batch.
    let resource = format!(
        " \thttps://storage.example/{} my é.png?sig=private-signature \t",
        "a".repeat(1_900_000)
    );
    assert_ne!(resource, resource.trim());
    assert_ne!(
        resource.trim(),
        thumbnail_common::canonicalize_resource_address(&resource)
    );
    let rest_payload = json!({"resource_address": resource, "specifications": vec![json!({
        "image_to_image": {"width": 0, "height": 64, "encoding_format": "PNG"}
    }); 1000]});
    let body_len = serde_json::to_vec(&rest_payload).unwrap().len();
    assert!(body_len > 1_900_000 && body_len < 2 * 1024 * 1024);
    let header = "h".repeat(4096);
    for grpc in [false, true] {
        let (dispatch, writer) = capture();
        async {
            let mut without_logging = None;
            for enabled in [false, true] {
                let mut access = config();
                access.access_log_enabled = enabled;
                access.access_log_headers = r#"{"caller":"x-caller"}"#.into();
                let mut headers = HeaderMap::new();
                headers.insert("x-caller", header.parse().unwrap());
                let (status, response_headers, bytes) = if grpc {
                    let response = grpc_request(
                        "CreateThumbnails",
                        proto::CreateThumbnailsRequest {
                            resource_address: resource.clone(),
                            specifications: vec![
                                proto::ThumbnailSpecification {
                                    specification: Some(
                                        proto::thumbnail_specification::Specification::ImageToImage(
                                            proto::ImageToImageSpecification {
                                                width: 0,
                                                height: 64,
                                                encoding_format: proto::ImageEncodingFormat::Png
                                                    as i32,
                                                transform_type: proto::TransformType::Fit as i32,
                                                crop_strategy: proto::CropStrategy::Center as i32,
                                                ..Default::default()
                                            }
                                        )
                                    ),
                                };
                                1000
                            ],
                        },
                        access,
                        headers,
                    )
                    .await;
                    assert_eq!(
                        tonic::Status::from_header_map(response.headers())
                            .unwrap()
                            .code(),
                        tonic::Code::InvalidArgument
                    );
                    let status = response.status();
                    let headers = response.headers().clone();
                    let bytes = to_bytes(Body::new(response.into_body()), usize::MAX)
                        .await
                        .unwrap();
                    (status, headers, bytes)
                } else {
                    let response = rest_post(
                        crate::http::tests::test_app_state(),
                        "/v1alpha/thumbnails",
                        rest_payload.clone(),
                        access,
                        headers,
                    )
                    .await;
                    assert_eq!(response.status(), 400);
                    let status = response.status();
                    let headers = response.headers().clone();
                    let bytes = to_bytes(response.into_body(), usize::MAX).await.unwrap();
                    (status, headers, bytes)
                };
                if enabled {
                    assert_eq!(Some((status, response_headers, bytes)), without_logging);
                } else {
                    without_logging = Some((status, response_headers, bytes));
                    assert!(captured(&writer).is_empty());
                }
            }
        }
        .with_subscriber(dispatch)
        .await;
        let records = captured(&writer);
        assert_eq!(records.len(), 1000);
        for (index, record) in records.iter().enumerate() {
            assert_eq!(record["request"]["index"], index);
            assert_eq!(
                record["request"]["params"]["resource_address"],
                "[resource address too long]"
            );
            assert_eq!(record["caller"], "[header value too long]");
            assert_eq!(record["response"]["status"], if grpc { 3 } else { 400 });
        }
        let output = serde_json::to_vec(&records).unwrap();
        assert!(
            output.len() < 1024 * 1024,
            "1000 access records should remain under 1 MiB, got {} bytes",
            output.len()
        );
    }
}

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
use axum::{
    body::{to_bytes, Body},
    http::Request,
};
use std::sync::Arc;
use std::time::Duration;
use thumbnail_common::{
    forward::ForwardArgs,
    test_fixtures::{
        mock_publisher_server::MockPublisherServer,
        mock_storage_server::{mock_storage, unique_test_address, FileOp, MetadataOp},
    },
    OutboundClients,
};
use tower::ServiceExt;
fn forwarding(worker: bool) -> ForwardArgs {
    ForwardArgs {
        forward_headers: "x-request-id,cookie,authorization,cache-control,traceparent"
            .parse()
            .unwrap(),
        forward_headers_to_worker: if worker { "x-request-id" } else { "" }.parse().unwrap(),
    }
}
async fn state(config: ForwardArgs) -> (crate::http::AppState, MockPublisherServer) {
    let publisher = MockPublisherServer::start().await;
    (state_with_publisher(config, &publisher), publisher)
}
fn state_with_publisher(
    config: ForwardArgs,
    publisher: &MockPublisherServer,
) -> crate::http::AppState {
    let mut state = crate::http::tests::test_app_state();
    state.outbound = Arc::new(OutboundClients {
        storage_channel: tonic::transport::Endpoint::from_shared(format!(
            "http://{}",
            state.runtime.endpoints.storage_grpc_endpoint
        ))
        .unwrap()
        .connect_lazy(),
        ..OutboundClients::for_tests_publishing_to(publisher.addr)
    });
    let mut runtime = state.runtime.clone();
    runtime.forwarding = config;
    state.runtime = Box::leak(Box::new(runtime));
    state
}
#[tokio::test]
async fn rest_read_forwards_selected_values_and_preserves_outcomes() {
    for enabled in [false, true] {
        let _probe = thumbnail_common::test_fixtures::trace_probe::probe();
        let (state, _publisher) = state(if enabled {
            forwarding(false)
        } else {
            ForwardArgs::default()
        })
        .await;
        let address = unique_test_address("forward-rest-read");
        let query = serde_urlencoded::to_string([(
            "association_target_resource_address",
            address.as_str(),
        )])
        .unwrap();
        let response = crate::http::app(state)
            .oneshot(
                Request::builder()
                    .uri(format!("/v1alpha/thumbnails?{query}"))
                    .header("authorization", "Bearer test-token")
                    .header("x-request-id", "one")
                    .header("x-request-id", "two")
                    .header("cookie", "session=opaque")
                    .header("cache-control", "inbound-cache")
                    .header(
                        "traceparent",
                        "00-11111111111111111111111111111111-1111111111111111-01",
                    )
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), 200);
        let calls = mock_storage().calls_for(&address);
        assert!(!calls.is_empty());
        for call in calls {
            assert_eq!(
                call.headers.get_all("x-request-id").iter().count(),
                if enabled { 2 } else { 0 }
            );
            assert_eq!(
                call.headers.get("cookie").map(|v| v.as_bytes()),
                if enabled {
                    Some(&b"session=opaque"[..])
                } else {
                    None
                }
            );
            assert_eq!(call.headers.get_all("authorization").iter().count(), 1);
            assert_eq!(call.headers.get_all("traceparent").iter().count(), 1);
            assert_ne!(
                call.headers.get("traceparent").unwrap(),
                "00-11111111111111111111111111111111-1111111111111111-01"
            );
            assert_eq!(
                call.headers.get("cache-control").unwrap(),
                "no-cache, no-store"
            );
        }
    }
}
#[tokio::test]
async fn grpc_create_captures_before_decoding_and_limits_durable_subset() {
    use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha::{
        thumbnail_service_client::ThumbnailServiceClient,
        thumbnail_service_server::ThumbnailServiceServer, CreateThumbnailsRequest,
    };
    for worker in [false, true] {
        let config = forwarding(worker);
        let (state, publisher) = state(config.clone()).await;
        let source = unique_test_address("forward-grpc-create");
        mock_storage().seed_blob(&source, vec![1]);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let (stop, stopped) = tokio::sync::oneshot::channel();
        let task = tokio::spawn(
            tonic::transport::Server::builder()
                .layer(ForwardLayer(config))
                .add_service(ThumbnailServiceServer::new(
                    crate::grpc::ThumbnailServiceImpl::new(state.outbound),
                ))
                .serve_with_incoming_shutdown(
                    tokio_stream::wrappers::TcpListenerStream::new(listener),
                    async {
                        let _ = stopped.await;
                    },
                ),
        );
        let mut client = ThumbnailServiceClient::connect(format!("http://{addr}"))
            .await
            .unwrap();
        let mut request = tonic::Request::new(CreateThumbnailsRequest {
            resource_address: source.clone(),
            specifications: vec![],
        });
        for (name, value) in [
            ("authorization", "Bearer test-token"),
            ("x-request-id", "first"),
            ("x-request-id", "second"),
            ("cookie", "session=opaque"),
            ("cache-control", "inbound-cache"),
        ] {
            request.metadata_mut().append(name, value.parse().unwrap());
        }
        let response = client
            .create_thumbnails(request)
            .await
            .unwrap()
            .into_inner();
        assert!(response.failed.is_empty());
        let calls = mock_storage().file_calls_for(&source);
        assert!(!calls.is_empty());
        for call in calls {
            assert_eq!(call.headers.get_all("x-request-id").iter().count(), 2);
        }
        let events = publisher.events();
        assert!(!events.is_empty());
        for event in events {
            assert_eq!(event.headers.get_all("x-request-id").iter().count(), 2);
            assert_eq!(event.headers.get("cookie").unwrap(), "session=opaque");
            assert_eq!(event.headers.get("cache-control").unwrap(), "inbound-cache");
            assert_eq!(event.headers.get_all("authorization").iter().count(), 1);
            assert!(event.message.get("forwarded_headers").is_some() == worker);
            if worker {
                let headers = event.message["forwarded_headers"].as_array().unwrap();
                assert_eq!(headers.len(), 2);
                assert!(headers.iter().all(|entry| entry["name"] == "x-request-id"));
            }
        }
        let _ = stop.send(());
        task.await.unwrap().unwrap();
    }
}
#[tokio::test]
async fn forwarding_does_not_change_rejected_operation_responses() {
    for (method, uri, body) in [
        ("GET", "/v1alpha/thumbnails", ""),
        ("POST", "/v1alpha/thumbnails", "{}"),
        ("POST", "/v1alpha/associations", "{}"),
        ("DELETE", "/v1alpha/associations", ""),
    ] {
        let mut results = Vec::new();
        for enabled in [false, true] {
            let (state, _publisher) = state(forwarding(false)).await;
            let mut builder = Request::builder()
                .method(method)
                .uri(uri)
                .header("authorization", "Bearer test-token")
                .header("content-type", "application/json");
            if enabled {
                builder = builder.header("x-request-id", "opaque-id");
            }
            let response = crate::http::app(state)
                .oneshot(builder.body(Body::from(body)).unwrap())
                .await
                .unwrap();
            results.push((
                response.status(),
                to_bytes(response.into_body(), 1024 * 1024).await.unwrap(),
            ));
        }
        assert_eq!(results[0], results[1], "{method} {uri}");
    }
}

#[tokio::test]
async fn all_rest_operations_forward_every_downstream_call_without_changing_responses() {
    thumbnail_common::test_fixtures::init_test_runtime_config("thumbnail-forward-outcomes");
    let address = unique_test_address("forward-outcomes-source");
    let thumbnail = unique_test_address("forward-outcomes-thumbnail");
    let association=serde_json::json!({"target_type":"FILE","thumbnail":{"resource_address":thumbnail,"resource_identity":"thumb-id"},"association_target":{"resource_address":address,"resource_identity":"source-id"},"specification":{"type":"IMAGE_TO_IMAGE","width":64,"height":64,"encoding_format":"PNG","transform_type":"SQUARE","crop_strategy":"CENTER","quality":85,"preserve_aspect_ratio":true}}).to_string();
    let read =
        serde_urlencoded::to_string([("association_target_resource_address", address.as_str())])
            .unwrap();
    let delete = serde_urlencoded::to_string([
        ("association_target_resource_address", address.as_str()),
        ("thumbnail_resource_address", thumbnail.as_str()),
    ])
    .unwrap();
    for (method, uri, body, status) in [
        (
            "POST",
            "/v1alpha/associations".to_string(),
            association.clone(),
            204,
        ),
        (
            "GET",
            format!("/v1alpha/thumbnails?{read}"),
            String::new(),
            200,
        ),
        (
            "POST",
            "/v1alpha/thumbnails".to_string(),
            serde_json::json!({"resource_address":address}).to_string(),
            202,
        ),
        (
            "DELETE",
            format!("/v1alpha/associations?{delete}"),
            String::new(),
            200,
        ),
    ] {
        let mut results = Vec::new();
        for present in [false, true] {
            mock_storage().seed_blob(&address, vec![1]);
            let (state, publisher) = state(forwarding(false)).await;
            let generated_count = state.runtime.thumbnail_defaults.thumbnail_sizes.len();
            let app = crate::http::app(state);
            if method == "DELETE" {
                let response = app
                    .clone()
                    .oneshot(
                        Request::builder()
                            .method("POST")
                            .uri("/v1alpha/associations")
                            .header("authorization", "Bearer test-token")
                            .header("content-type", "application/json")
                            .body(Body::from(association.clone()))
                            .unwrap(),
                    )
                    .await
                    .unwrap();
                assert_eq!(response.status(), 204);
                // Wait for the setup request's detached notification before taking
                // the baseline; it must not count as evidence for DELETE.
                publisher.await_events(1, Duration::from_secs(3)).await;
            }
            let before = [&address, &thumbnail].map(|resource| {
                (
                    resource,
                    mock_storage().calls_for(resource).len(),
                    mock_storage().file_calls_for(resource).len(),
                )
            });
            let published_before = publisher.events().len();
            let mut request = Request::builder()
                .method(method)
                .uri(&uri)
                .header("authorization", "Bearer test-token")
                .header("content-type", "application/json");
            if present {
                request = request.header("x-request-id", "correlation");
            }
            let response = app
                .oneshot(request.body(Body::from(body.clone())).unwrap())
                .await
                .unwrap();
            assert_eq!(response.status(), status, "{method} {uri}");
            results.push((
                response.status(),
                to_bytes(response.into_body(), 1024 * 1024).await.unwrap(),
            ));
            let (event_type, event_count) = match (method, uri.as_str()) {
                ("POST", "/v1alpha/associations") => ("omni.thumbnail.associated", 1),
                ("POST", "/v1alpha/thumbnails") => ("omni.thumbnail.generate", generated_count),
                ("DELETE", _) => ("omni.thumbnail.disassociated", 1),
                ("GET", _) => ("", 0),
                _ => unreachable!(),
            };
            let published = publisher
                .await_events(published_before + event_count, Duration::from_secs(3))
                .await;
            let published = &published[published_before..];
            assert_eq!(published.len(), event_count, "{method} {uri}");
            for event in published {
                assert_eq!(event.event_type, event_type);
                assert_forwarded_request_id(&event.headers, present);
            }
            let mut metadata = Vec::new();
            let mut files = Vec::new();
            for (resource, metadata_before, files_before) in before {
                metadata.extend(
                    mock_storage()
                        .calls_for(resource)
                        .into_iter()
                        .skip(metadata_before),
                );
                files.extend(
                    mock_storage()
                        .file_calls_for(resource)
                        .into_iter()
                        .skip(files_before),
                );
            }
            for call in &metadata {
                assert_forwarded_request_id(&call.headers, present);
            }
            for call in &files {
                assert_forwarded_request_id(&call.headers, present);
            }
            match (method, uri.as_str()) {
                ("POST", "/v1alpha/associations") => {
                    for resource in [&address, &thumbnail] {
                        assert!(
                            metadata.iter().any(|call| {
                                call.op == MetadataOp::Update && &call.address == resource
                            }),
                            "{method} {uri} must update metadata for {resource}"
                        );
                    }
                }
                ("DELETE", _) => {
                    // Targeted disassociation enumerates and removes only the
                    // source-side link. It leaves thumbnail metadata and blobs
                    // intact; deleting both sides belongs to source-deletion sweep.
                    for expected in [MetadataOp::Query, MetadataOp::Delete] {
                        assert!(
                            metadata
                                .iter()
                                .any(|call| { call.op == expected && call.address == address }),
                            "{method} {uri} must make a {expected:?} call for {address}"
                        );
                    }
                    assert!(metadata.iter().all(|call| call.address == address));
                    assert!(files.is_empty());
                }
                ("GET", _) => assert!(metadata
                    .iter()
                    .any(|call| call.op == MetadataOp::Query && call.address == address)),
                ("POST", "/v1alpha/thumbnails") => {
                    assert!(files
                        .iter()
                        .any(|call| call.op == FileOp::Stat && call.address == address));
                    assert!(
                        event_count > 0,
                        "CreateThumbnails must publish at least one specification"
                    );
                }
                _ => unreachable!(),
            }
            publisher.shutdown().await;
        }
        assert_eq!(results[0], results[1], "{method} {uri}");
    }
}

fn assert_forwarded_request_id(headers: &tonic::codegen::http::HeaderMap, present: bool) {
    let values = headers
        .get_all("x-request-id")
        .iter()
        .map(|value| value.as_bytes())
        .collect::<Vec<_>>();
    assert_eq!(
        values,
        if present {
            vec![&b"correlation"[..]]
        } else {
            vec![]
        }
    );
}

/// The live failure used 8576 bytes of selected headers. Queue serialization
/// bounded the event body, but synchronous Publish still sent the original
/// headers plus its service credential and failed at the peer's 8 KiB limit.
#[tokio::test]
async fn multi_spec_create_fits_the_publisher_header_limit_after_authentication() {
    use thumbnail_common::test_fixtures::mock_publisher_server::PublisherBehavior;

    const PEER_LIMIT: u32 = 8 * 1024;
    const REQUEST_ID: &str = "5b5f398e-6861-422a-8466-6bba5bacf2d9";
    const INITIAL_TOKEN: &str = "initial-budget-token";
    let _probe = thumbnail_common::test_fixtures::trace_probe::probe();
    let service_token = "s".repeat(1455);
    let service_authorization = format!("Bearer {service_token}");
    let caller_authorization = format!("Bearer {}", "c".repeat(2390));

    for (oversized, refresh) in [(false, false), (true, false), (true, true)] {
        let publisher = MockPublisherServer::start_with_behavior_and_header_limit(
            if refresh {
                PublisherBehavior::UnauthenticatedThenSucceed
            } else {
                PublisherBehavior::Succeed
            },
            PEER_LIMIT,
        )
        .await;
        let storage = thumbnail_common::test_fixtures::mock_storage_server::MockStorageServer::start_with_header_limit(PEER_LIMIT).await;
        let mut state = state_with_publisher(
            ForwardArgs {
                forward_headers: "x-request-id".parse().unwrap(),
                forward_headers_to_worker: "x-request-id".parse().unwrap(),
            },
            &publisher,
        );
        state.outbound = Arc::new(OutboundClients {
            storage_channel: tonic::transport::Endpoint::from_shared(format!(
                "http://{}",
                storage.addr()
            ))
            .unwrap()
            .connect_lazy(),
            event_publishing_channel: state.outbound.event_publishing_channel.clone(),
            ..OutboundClients::for_tests_with_token(&service_token)
        });
        if refresh {
            state.outbound = Arc::new(OutboundClients {
                storage_channel: state.outbound.storage_channel.clone(),
                ..publisher
                    .outbound_with_refreshing_token(INITIAL_TOKEN, &service_token)
                    .as_ref()
                    .clone()
            });
        }
        let source = unique_test_address("forward-multi-spec-peer-budget");
        storage.seed_blob(&source, vec![1]);
        let mut selected = vec![REQUEST_ID.to_string()];
        if oversized {
            selected.extend((0..9).map(|index| {
                let prefix = format!("nonsecret-{index}-");
                format!("{prefix}{}", "b".repeat(900 - prefix.len()))
            }));
            assert_eq!(
                selected
                    .iter()
                    .map(|value| 12 + value.len() + 32)
                    .sum::<usize>(),
                8576
            );
        }
        let body = serde_json::json!({
            "resource_address": source,
            "specifications": ([88, 89, 90].map(|width| serde_json::json!({
                "image_to_image": {
                    "encoding_format": "PNG", "width": width, "height": width,
                    "transform_type": "SQUARE", "crop_strategy": "CENTER"
                }
            })))
        });
        let mut request = Request::builder()
            .method("POST")
            .uri("/v1alpha/thumbnails")
            .header("authorization", &caller_authorization)
            .header("content-type", "application/json");
        for value in &selected {
            request = request.header("x-request-id", value);
        }
        let response = tokio::time::timeout(
            Duration::from_secs(5),
            crate::http::app(state).oneshot(request.body(Body::from(body.to_string())).unwrap()),
        )
        .await
        .expect("the three publishes must finish")
        .unwrap();
        assert_eq!(response.status(), 202);
        let response: serde_json::Value =
            serde_json::from_slice(&to_bytes(response.into_body(), 1024 * 1024).await.unwrap())
                .unwrap();
        assert_eq!(response["failed"], serde_json::json!([]), "{response}");

        // This recorder sits behind a real HTTP/2 decoder with an 8 KiB limit;
        // reaching it proves the complete request, not just the event, fits.
        let expected_attempts = if refresh { 4 } else { 3 };
        let events = publisher
            .await_events(expected_attempts, Duration::from_secs(3))
            .await;
        assert_eq!(events.len(), expected_attempts);
        if refresh {
            // A larger refreshed credential requires a fresh budget decision;
            // reusing the first attempt's selected values would overflow.
            assert!(
                events[1].headers.get_all("x-request-id").iter().count()
                    < events[0].headers.get_all("x-request-id").iter().count()
            );
            assert_eq!(events[0].message, events[1].message);
        }
        for (attempt, event) in events.into_iter().enumerate() {
            assert_eq!(event.event_type, "omni.thumbnail.generate");
            let expected_authorization = if refresh && attempt == 0 {
                format!("Bearer {INITIAL_TOKEN}")
            } else {
                service_authorization.clone()
            };
            assert_eq!(
                event.authorization.as_deref(),
                Some(expected_authorization.as_str())
            );
            assert_eq!(event.headers.get_all("authorization").iter().count(), 1);
            assert_eq!(event.headers.get_all("traceparent").iter().count(), 1);
            assert!(event.headers.contains_key("grpc-timeout"));
            let received = event
                .headers
                .get_all("x-request-id")
                .iter()
                .map(|value| value.to_str().unwrap().to_string())
                .collect::<Vec<_>>();
            assert_eq!(received.first().map(String::as_str), Some(REQUEST_ID));
            if oversized {
                assert!(received.len() > 1 && received.len() < selected.len());
                assert_eq!(received, selected[..received.len()]);
            } else {
                assert_eq!(received, selected);
            }
            let durable = event.message["forwarded_headers"].as_array().unwrap();
            assert_eq!(durable[0]["value"], REQUEST_ID);
            assert!(!event.message.to_string().contains(&service_token));
            assert!(!event.message.to_string().contains(&caller_authorization));
        }
        let stat_calls = storage.file_calls_for(&source);
        assert_eq!(stat_calls.len(), 1);
        assert_eq!(stat_calls[0].op, FileOp::Stat);
        assert_eq!(
            stat_calls[0].headers.get("authorization").unwrap(),
            caller_authorization.as_str()
        );
        assert_eq!(
            stat_calls[0].headers.get("x-request-id").unwrap(),
            REQUEST_ID
        );
        publisher.shutdown().await;
    }
}

#[tokio::test]
async fn multi_spec_create_warns_once_and_omits_oversized_context_from_every_event() {
    use std::sync::Mutex;
    use tracing::instrument::WithSubscriber as _;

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

    let (state, publisher) = state(ForwardArgs {
        forward_headers: "authorization,x-context,x-request-id".parse().unwrap(),
        forward_headers_to_worker: "x-context,x-request-id".parse().unwrap(),
    })
    .await;
    let source = unique_test_address("forward-multi-spec-warning");
    mock_storage().seed_blob(&source, vec![1]);
    let private_context = format!(
        "sensitive-fanout-{}",
        "s".repeat(1500 - "sensitive-fanout-".len())
    );
    let caller_authorization = "Bearer caller-token";
    let body = serde_json::json!({
        "resource_address": source,
        "specifications": ([64, 96, 128].map(|width| serde_json::json!({
            "image_to_image": {
                "encoding_format": "PNG", "width": width, "height": width,
                "transform_type": "SQUARE", "crop_strategy": "CENTER"
            }
        })))
    });
    let captured = Arc::new(Mutex::new(Vec::new()));
    let writer = Arc::clone(&captured);
    let subscriber = tracing_subscriber::fmt()
        .without_time()
        .with_ansi(false)
        .with_max_level(tracing::Level::WARN)
        .with_writer(move || LogWriter(Arc::clone(&writer)))
        .finish();
    let response = crate::http::app(state)
        .oneshot(
            Request::builder()
                .method("POST")
                .uri("/v1alpha/thumbnails")
                .header("authorization", caller_authorization)
                .header("x-context", &private_context)
                .header("x-request-id", "correlation")
                .header("content-type", "application/json")
                .body(Body::from(body.to_string()))
                .unwrap(),
        )
        .with_subscriber(thumbnail_common::test_fixtures::tracing_capture::dispatch(
            subscriber,
        ))
        .await
        .unwrap();
    assert_eq!(response.status(), 202);
    let response: serde_json::Value =
        serde_json::from_slice(&to_bytes(response.into_body(), 1024 * 1024).await.unwrap())
            .unwrap();
    assert_eq!(response["failed"], serde_json::json!([]));

    let events = publisher.await_events(3, Duration::from_secs(3)).await;
    assert_eq!(events.len(), 3);
    for event in events {
        assert_eq!(event.event_type, "omni.thumbnail.generate");
        assert_eq!(
            event.message["forwarded_headers"],
            serde_json::json!([{"name":"x-request-id", "value":"correlation"}])
        );
        assert_forwarded_request_id(&event.headers, true);
        assert_eq!(event.headers.get_all("authorization").iter().count(), 1);
        assert_eq!(event.authorization.as_deref(), Some("Bearer test-token"));
    }
    let stat_calls = mock_storage().file_calls_for(&source);
    assert_eq!(stat_calls.len(), 1);
    assert_eq!(stat_calls[0].op, FileOp::Stat);
    assert_eq!(
        stat_calls[0].headers.get("authorization").unwrap(),
        caller_authorization,
        "synchronous storage authorization must receive the caller credential"
    );
    assert_forwarded_request_id(&stat_calls[0].headers, true);
    let warnings = String::from_utf8(captured.lock().unwrap().clone()).unwrap();
    assert_eq!(
        warnings.lines().count(),
        1,
        "one aggregate warning for all three specifications: {warnings}"
    );
    assert!(warnings.contains("WARN") && warnings.contains("x-context"));
    assert!(warnings.contains("1024") && warnings.contains("1500 bytes"));
    assert!(!warnings.contains(caller_authorization));
    assert!(!warnings.contains("sensitive-fanout-"));
    publisher.shutdown().await;
}

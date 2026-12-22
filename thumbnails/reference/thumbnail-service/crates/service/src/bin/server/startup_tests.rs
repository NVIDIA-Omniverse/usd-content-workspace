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

//! Exercise execution-mode selection and both transport stacks from the actual
//! server entry path, without assembling AppState or ThumbnailServiceImpl here.

use super::*;
use image::{DynamicImage, ImageFormat, RgbaImage};
use serde_json::json;
use thumbnail_common::storage::association::THUMBNAIL_METADATA_KEY;
use thumbnail_common::test_fixtures::{
    init_test_runtime_config,
    mock_publisher_server::MockPublisherServer,
    mock_storage_server::{mock_storage, unique_test_address, FileOp},
};
use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha::{
    self as proto, thumbnail_service_client::ThumbnailServiceClient,
    thumbnail_specification::Specification,
};

async fn assert_startup_generation_mode(synchronous: bool) {
    let mut runtime = init_test_runtime_config("production-generation-startup").clone();
    runtime.service.synchronous_mode = synchronous;
    runtime.service.outbound_request_timeout = Duration::from_secs(5);
    runtime.processing = Default::default();
    let runtime = Box::leak(Box::new(runtime));
    let publisher = MockPublisherServer::start().await;
    let outbound = Arc::new(OutboundClients {
        storage_channel: tonic::transport::Endpoint::from_shared(format!(
            "http://{}",
            runtime.endpoints.storage_grpc_endpoint
        ))
        .unwrap()
        .connect_lazy(),
        ..OutboundClients::for_tests_publishing_to(publisher.addr)
    });
    let grpc_healthy = Arc::new(AtomicBool::new(false));
    let (shutdown_tx, shutdown_rx) = watch::channel(false);

    // The production supervisor binds by address. Reserve both numbers at once
    // so the kernel cannot hand us the same ephemeral port twice, then release
    // them immediately before exercising that real bind path.
    let http_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let grpc_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let http_addr = http_listener.local_addr().unwrap().to_string();
    let grpc_addr = grpc_listener.local_addr().unwrap().to_string();
    drop((http_listener, grpc_listener));
    let server = tokio::spawn(run_http_and_grpc_until_either_exits(
        http_addr.clone(),
        grpc_addr.clone(),
        outbound,
        runtime,
        grpc_healthy.clone(),
        shutdown_tx.clone(),
        shutdown_rx,
    ));
    tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            assert!(
                !server.is_finished(),
                "production startup exited before readiness"
            );
            if grpc_healthy.load(Ordering::Relaxed)
                && tokio::net::TcpStream::connect(&http_addr).await.is_ok()
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("both production transports must start within the deadline");

    let mut bytes = std::io::Cursor::new(Vec::new());
    DynamicImage::ImageRgba8(RgbaImage::new(4, 3))
        .write_to(&mut bytes, ImageFormat::Png)
        .unwrap();
    let http_client = reqwest::Client::builder()
        .timeout(Duration::from_secs(10))
        .build()
        .unwrap();
    let channel = tonic::transport::Endpoint::from_shared(format!("http://{grpc_addr}"))
        .unwrap()
        .connect_timeout(Duration::from_secs(5))
        .timeout(Duration::from_secs(10))
        .connect()
        .await
        .unwrap();
    let mut grpc_client = ThumbnailServiceClient::new(channel);

    for transport in ["http", "grpc"] {
        let source = format!("{}.png", unique_test_address(transport));
        mock_storage().seed_blob(&source, bytes.get_ref().clone());
        if transport == "http" {
            let response = http_client
                .post(format!("http://{http_addr}/v1alpha/thumbnails"))
                .bearer_auth("startup-caller")
                .json(&json!({
                    "resource_address": source,
                    "specifications": [{ "image_to_image": {
                        "width": 2, "height": 2, "encoding_format": "PNG",
                        "transform_type": "FIT", "crop_strategy": "CENTER",
                        "quality": 85, "preserve_aspect_ratio": true,
                    }}],
                }))
                .send()
                .await
                .unwrap();
            assert_eq!(response.status(), reqwest::StatusCode::ACCEPTED);
            assert_eq!(
                response.json::<serde_json::Value>().await.unwrap(),
                json!({"failed": []})
            );
        } else {
            let mut request = tonic::Request::new(proto::CreateThumbnailsRequest {
                resource_address: source.clone(),
                specifications: vec![proto::ThumbnailSpecification {
                    specification: Some(Specification::ImageToImage(
                        proto::ImageToImageSpecification {
                            processor_identity: proto::ProcessorIdentity::ImageToImage as i32,
                            encoding_format: proto::ImageEncodingFormat::Png as i32,
                            width: 2,
                            height: 2,
                            transform_type: proto::TransformType::Fit as i32,
                            crop_strategy: proto::CropStrategy::Center as i32,
                            quality: Some(85),
                            preserve_aspect_ratio: Some(true),
                        },
                    )),
                }],
            });
            request
                .metadata_mut()
                .insert("authorization", "Bearer startup-caller".parse().unwrap());
            assert!(grpc_client
                .create_thumbnails(request)
                .await
                .unwrap()
                .into_inner()
                .failed
                .is_empty());
        }

        let (parent, name) = source.rsplit_once('/').unwrap();
        let destination = format!("{parent}/.thumbs/2x2/{name}.auto.png");
        let file_calls = mock_storage().file_calls_for(&source);
        assert!(file_calls.iter().any(|call| call.op == FileOp::Stat));
        if synchronous {
            // Check completion immediately after each response. A missing
            // InlineGeneration on either transport instead publishes work and
            // returns success, so status-code assertions alone miss the defect.
            let output = mock_storage()
                .blob(&destination)
                .expect("sync startup must upload inline");
            image::load_from_memory(&output).expect("uploaded output must be an image");
            assert!(file_calls.iter().any(|call| call.op == FileOp::Read));
            let reverse = mock_storage().metadata(&destination);
            let association = reverse
                .get(THUMBNAIL_METADATA_KEY)
                .expect("inline association must complete");
            assert_eq!(
                association["association_target"]["resource_address"],
                source
            );
            assert!(mock_storage()
                .metadata(&source)
                .values()
                .any(|value| value == association));
            assert!(
                publisher.events().is_empty(),
                "inline startup must not publish work"
            );
        } else {
            assert!(!mock_storage().has_blob(&destination));
            assert!(!file_calls.iter().any(|call| call.op == FileOp::Read));
            assert!(mock_storage().metadata(&source).is_empty());
            let events = publisher.events();
            let matching: Vec<_> = events
                .iter()
                .filter(|event| {
                    event.message_str("/source/resource_address") == Some(source.as_str())
                })
                .collect();
            assert_eq!(
                matching.len(),
                1,
                "async startup must publish one task per request"
            );
            assert_eq!(
                matching[0].event_type,
                thumbnail_common::work_events::GENERATE_EVENT_TYPE
            );
            assert_eq!(
                matching[0].message_str("/destination_resource_address"),
                Some(destination.as_str())
            );
        }
    }

    shutdown_tx.send(true).unwrap();
    let had_error = tokio::time::timeout(Duration::from_secs(5), server)
        .await
        .expect("both production transports must shut down")
        .unwrap();
    assert!(!had_error, "production servers must stop cleanly");
}

#[tokio::test]
#[serial_test::serial]
async fn synchronous_startup_wires_inline_generation_into_both_transports() {
    assert_startup_generation_mode(true).await;
}

#[tokio::test]
#[serial_test::serial]
async fn asynchronous_startup_wires_publication_into_both_transports() {
    assert_startup_generation_mode(false).await;
}

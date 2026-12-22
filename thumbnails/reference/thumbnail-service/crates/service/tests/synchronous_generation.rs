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

//! The real HTTP/gRPC routes against the existing stateful Storage double.
//! Small images exercise shared conversion, credentials and association without
//! introducing a second codec fixture matrix or a new public response contract.

use std::sync::{atomic::AtomicBool, Arc};
use std::time::Duration;

use image::{DynamicImage, ImageFormat, Rgba, RgbaImage};
use serde_json::{json, Value};
use thumbnail_common::storage::association::THUMBNAIL_METADATA_KEY;
use thumbnail_common::test_fixtures::mock_publisher_server::MockPublisherServer;
use thumbnail_common::test_fixtures::mock_storage_server::{
    mock_identity_for, mock_storage, unique_test_address, FileOp, MetadataOp,
};
use thumbnail_common::{OutboundClients, RuntimeConfigArgs};
use thumbnail_convert::{convert, CropStrategy, DecodeLimits, ImageSpec, OutputFormat, Transform};
use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha::{
    self as proto, thumbnail_service_client::ThumbnailServiceClient,
    thumbnail_service_server::ThumbnailServiceServer, thumbnail_specification::Specification,
};
use thumbnail_service::{generation::InlineGeneration, grpc::ThumbnailServiceImpl, http::AppState};
use tokio::task::JoinHandle;
use tokio_stream::wrappers::TcpListenerStream;
use tonic::{transport::Channel, Code, Request};

const CALLER: &str = "inline-caller-token";
const REQUEST_ID: &str = "inline-request-correlation";

#[derive(Clone, Copy, Debug)]
enum Transport {
    Http,
    Grpc,
}
const TRANSPORTS: [Transport; 2] = [Transport::Http, Transport::Grpc];

struct Harness {
    http: String,
    grpc: ThumbnailServiceClient<Channel>,
    publisher: MockPublisherServer,
    servers: Vec<JoinHandle<()>>,
}

impl Harness {
    async fn start(timeout: Duration) -> Self {
        Self::start_with_forwarding(timeout, false).await
    }

    async fn start_with_forwarding(timeout: Duration, forwarding: bool) -> Self {
        Self::start_with_config(timeout, forwarding, |_| {}).await
    }

    async fn start_with_config(
        timeout: Duration,
        forwarding: bool,
        configure: impl FnOnce(&mut RuntimeConfigArgs),
    ) -> Self {
        let mut runtime = thumbnail_common::test_fixtures::init_test_runtime_config(
            "thumbnail-inline-integration",
        )
        .clone();
        runtime.service.synchronous_mode = true;
        runtime.service.outbound_request_timeout = timeout;
        runtime.forwarding.forward_headers = if forwarding {
            "x-request-id,authorization"
        } else {
            ""
        }
        .parse()
        .unwrap();
        runtime.forwarding.forward_headers_to_worker = "".parse().unwrap();
        // Keep independent from CI's worker environment overrides.
        runtime.processing = Default::default();
        runtime.processing.max_concurrent_conversions = 1;
        configure(&mut runtime);
        let runtime: &'static RuntimeConfigArgs = Box::leak(Box::new(runtime));
        let publisher = MockPublisherServer::start().await;
        let outbound = Arc::new(OutboundClients {
            storage_channel: tonic::transport::Endpoint::from_shared(format!(
                "http://{}",
                runtime.endpoints.storage_grpc_endpoint
            ))
            .unwrap()
            .connect_lazy(),
            // Deliberately supply a live publisher: inline association must not use it.
            ..OutboundClients::for_tests_publishing_to(publisher.addr)
        });
        let generation = Arc::new(InlineGeneration::new(outbound.clone(), runtime).unwrap());
        let http_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let http = format!("http://{}", http_listener.local_addr().unwrap());
        let router = thumbnail_service::http::app(AppState {
            outbound: outbound.clone(),
            generation: Some(generation.clone()),
            runtime,
            grpc_healthy: Arc::new(AtomicBool::new(true)),
        });
        let http_task = tokio::spawn(async move {
            axum::serve(http_listener, router).await.unwrap();
        });
        let grpc_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let endpoint = format!("http://{}", grpc_listener.local_addr().unwrap());
        let mut service = ThumbnailServiceImpl::new(outbound);
        service.generation = Some(generation);
        let grpc_task = tokio::spawn(async move {
            tonic::transport::Server::builder()
                .layer(thumbnail_service::forward::ForwardLayer(
                    runtime.forwarding.clone(),
                ))
                .add_service(ThumbnailServiceServer::new(service))
                .serve_with_incoming(TcpListenerStream::new(grpc_listener))
                .await
                .unwrap();
        });
        Self {
            http,
            grpc: ThumbnailServiceClient::connect(endpoint).await.unwrap(),
            publisher,
            servers: vec![http_task, grpc_task],
        }
    }

    async fn create(&self, transport: Transport, source: &str, widths: &[u32]) -> Reply {
        self.create_with_optional_defaults(transport, source, widths, false)
            .await
    }

    async fn create_with_optional_defaults(
        &self,
        transport: Transport,
        source: &str,
        widths: &[u32],
        use_defaults: bool,
    ) -> Reply {
        match transport {
            Transport::Http => {
                let response = reqwest::Client::new()
                    .post(format!("{}/v1alpha/thumbnails", self.http))
                    .bearer_auth(CALLER)
                    .header("x-request-id", REQUEST_ID)
                    .json(&json!({
                        "resource_address": source,
                        "specifications": widths.iter().map(|width| {
                            let mut spec = json!({
                                "width": width, "height": width, "encoding_format": "PNG",
                                "transform_type": "FIT", "crop_strategy": "CENTER",
                                "quality": 85, "preserve_aspect_ratio": true
                            });
                            if use_defaults {
                                spec.as_object_mut().unwrap().remove("quality");
                                spec.as_object_mut().unwrap().remove("preserve_aspect_ratio");
                            }
                            json!({"image_to_image": spec})
                        }).collect::<Vec<_>>()
                    }))
                    .send()
                    .await
                    .unwrap();
                let code = match response.status().as_u16() {
                    202 => Code::Ok,
                    400 => Code::InvalidArgument,
                    401 => Code::Unauthenticated,
                    403 => Code::PermissionDenied,
                    404 => Code::NotFound,
                    502 => Code::Internal,
                    other => panic!("unexpected HTTP status {other}"),
                };
                let body: Value = response.json().await.unwrap();
                if code == Code::Ok {
                    assert_eq!(body.as_object().unwrap().len(), 1, "{body}");
                    Reply {
                        code,
                        failed: body["failed"]
                            .as_array()
                            .unwrap()
                            .iter()
                            .map(|failure| {
                                (
                                    failure["specification"]["image_to_image"]["width"]
                                        .as_u64()
                                        .unwrap() as u32,
                                    failure["error_message"].as_str().unwrap().to_string(),
                                )
                            })
                            .collect(),
                    }
                } else {
                    assert!(body["error_message"].is_string(), "{body}");
                    Reply {
                        code,
                        failed: vec![],
                    }
                }
            }
            Transport::Grpc => {
                let mut request = Request::new(proto::CreateThumbnailsRequest {
                    resource_address: source.to_string(),
                    specifications: widths
                        .iter()
                        .map(|&width| {
                            let mut spec = specification(width);
                            if use_defaults {
                                let Some(Specification::ImageToImage(ref mut image)) =
                                    spec.specification
                                else {
                                    unreachable!()
                                };
                                image.quality = None;
                                image.preserve_aspect_ratio = None;
                            }
                            spec
                        })
                        .collect(),
                });
                request
                    .metadata_mut()
                    .insert("authorization", format!("Bearer {CALLER}").parse().unwrap());
                request
                    .metadata_mut()
                    .insert("x-request-id", REQUEST_ID.parse().unwrap());
                match self.grpc.clone().create_thumbnails(request).await {
                    Ok(response) => Reply {
                        code: Code::Ok,
                        failed: response
                            .into_inner()
                            .failed
                            .into_iter()
                            .map(|failure| {
                                let Some(Specification::ImageToImage(spec)) =
                                    failure.specification.unwrap().specification
                                else {
                                    panic!("image spec")
                                };
                                (spec.width, failure.error_message)
                            })
                            .collect(),
                    },
                    Err(status) => Reply {
                        code: status.code(),
                        failed: vec![],
                    },
                }
            }
        }
    }
}

impl Drop for Harness {
    fn drop(&mut self) {
        for task in &self.servers {
            task.abort();
        }
    }
}

#[derive(Debug)]
struct Reply {
    code: Code,
    failed: Vec<(u32, String)>,
}

fn specification(width: u32) -> proto::ThumbnailSpecification {
    proto::ThumbnailSpecification {
        specification: Some(Specification::ImageToImage(
            proto::ImageToImageSpecification {
                processor_identity: proto::ProcessorIdentity::ImageToImage as i32,
                encoding_format: proto::ImageEncodingFormat::Png as i32,
                width,
                height: width,
                transform_type: proto::TransformType::Fit as i32,
                crop_strategy: proto::CropStrategy::Center as i32,
                quality: Some(85),
                preserve_aspect_ratio: Some(true),
            },
        )),
    }
}

fn png_bytes() -> Vec<u8> {
    // Same generated-raster fixture style as task-worker/tests/pipeline.rs.
    let image = RgbaImage::from_fn(4, 3, |x, y| Rgba([x as u8, y as u8, 128, 255]));
    let mut bytes = Vec::new();
    DynamicImage::ImageRgba8(image)
        .write_to(&mut std::io::Cursor::new(&mut bytes), ImageFormat::Png)
        .unwrap();
    bytes
}

fn source(label: &str) -> String {
    format!("{}.png", unique_test_address(label))
}

fn destination(source: &str, width: u32) -> String {
    let (parent, name) = source.rsplit_once('/').unwrap();
    format!("{parent}/.thumbs/{width}x{width}/{name}.auto.png")
}

fn assert_generated(source: &str, width: u32, input: &[u8]) {
    let address = destination(source, width);
    let expected = convert(
        input.to_vec(),
        &ImageSpec {
            width,
            height: width,
            format: OutputFormat::Png,
            transform: Transform::Fit,
            crop: CropStrategy::Center,
            quality: 85,
            preserve_aspect_ratio: true,
        },
        &DecodeLimits::default(),
    )
    .unwrap();
    assert_eq!(mock_storage().blob(&address).unwrap(), expected);
    assert_associated(source, width);
    let calls = mock_storage().file_calls_for(&address);
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0].op, FileOp::Write);
    assert_eq!(calls[0].authorization.as_deref(), Some("Bearer test-token"));
    assert!(mock_storage()
        .calls_for(&address)
        .iter()
        .all(|call| call.authorization.as_deref() == Some("Bearer test-token")));
}

fn assert_associated(source: &str, width: u32) {
    let address = destination(source, width);
    let metadata = mock_storage().metadata(&address);
    let association = &metadata[THUMBNAIL_METADATA_KEY];
    // PNG bytes do not encode quality, so verify the resolved optional fields
    // in the persisted association as well as comparing generated output.
    assert_eq!(association["specification"]["quality"], json!(85.0));
    assert_eq!(association["specification"]["preserve_aspect_ratio"], true);
    assert_eq!(association["thumbnail"]["resource_address"], address);
    assert_eq!(
        association["thumbnail"]["resource_identity"],
        mock_identity_for(&address)
    );
    assert_eq!(
        association["association_target"]["resource_address"],
        source
    );
    assert!(mock_storage()
        .metadata(source)
        .values()
        .any(|value| value == association));
}

#[tokio::test]
async fn both_transports_complete_generation_with_existing_responses_and_credentials() {
    let harness = Harness::start(Duration::from_secs(10)).await;
    let bytes = png_bytes();
    for transport in TRANSPORTS {
        let source = source("inline-success");
        mock_storage().seed_blob(&source, bytes.clone());
        let reply = harness.create(transport, &source, &[2, 3]).await;
        assert_eq!(reply.code, Code::Ok, "{transport:?}: {reply:?}");
        assert!(reply.failed.is_empty());
        for width in [2, 3] {
            assert_generated(&source, width, &bytes);
        }
        let calls = mock_storage().file_calls_for(&source);
        assert_eq!(
            calls.iter().map(|call| call.op).collect::<Vec<_>>(),
            vec![FileOp::Stat, FileOp::Read, FileOp::Read]
        );
        assert!(calls
            .iter()
            .all(|call| call.authorization.as_deref() == Some("Bearer inline-caller-token")));
        assert!(mock_storage()
            .calls_for(&source)
            .iter()
            .all(|call| call.authorization.as_deref() == Some("Bearer test-token")));
    }
    assert!(harness
        .publisher
        .settle(Duration::from_millis(50))
        .await
        .is_empty());
}

#[tokio::test]
async fn both_transports_generate_defaults_and_resolve_optional_fields_inline() {
    let harness = Harness::start_with_config(Duration::from_secs(10), false, |runtime| {
        runtime.thumbnail_defaults.thumbnail_sizes = "2x2,3x3".parse().unwrap();
        runtime.thumbnail_defaults.thumbnail_transform_type = thumbnail_common::TransformType::Fit;
        runtime.thumbnail_defaults.thumbnail_crop_strategy = thumbnail_common::CropStrategy::Center;
    })
    .await;
    let bytes = png_bytes();
    for transport in TRANSPORTS {
        let default_source = source("inline-default-sizes");
        mock_storage().seed_blob(&default_source, bytes.clone());
        let reply = harness.create(transport, &default_source, &[]).await;
        assert_eq!(reply.code, Code::Ok, "{transport:?}: {reply:?}");
        assert!(reply.failed.is_empty());
        for width in [2, 3] {
            assert_generated(&default_source, width, &bytes);
        }
        let optional_source = source("inline-optional-defaults");
        mock_storage().seed_blob(&optional_source, bytes.clone());
        let reply = harness
            .create_with_optional_defaults(transport, &optional_source, &[2], true)
            .await;
        assert_eq!(reply.code, Code::Ok, "{transport:?}: {reply:?}");
        assert!(reply.failed.is_empty());
        assert_generated(&optional_source, 2, &bytes);
    }
    assert!(harness
        .publisher
        .settle(Duration::from_millis(50))
        .await
        .is_empty());
}

#[tokio::test]
async fn both_transports_execute_duplicate_specifications_without_duplicate_associations() {
    let harness = Harness::start(Duration::from_secs(10)).await;
    for transport in TRANSPORTS {
        let source = source("inline-duplicate-specifications");
        mock_storage().seed_blob(&source, png_bytes());
        let reply = harness.create(transport, &source, &[2, 2]).await;
        assert_eq!(reply.code, Code::Ok, "{transport:?}: {reply:?}");
        assert!(reply.failed.is_empty());
        assert_eq!(
            mock_storage()
                .file_calls_for(&source)
                .iter()
                .filter(|call| call.op == FileOp::Read)
                .count(),
            2
        );
        assert_eq!(
            mock_storage()
                .file_calls_for(&destination(&source, 2))
                .iter()
                .filter(|call| call.op == FileOp::Write)
                .count(),
            2
        );
        assert_eq!(mock_storage().metadata(&source).len(), 1);
        assert_associated(&source, 2);
    }
    assert!(harness
        .publisher
        .settle(Duration::from_millis(50))
        .await
        .is_empty());
}

#[tokio::test]
async fn both_transports_apply_existing_image_bounds_before_upload() {
    for bound in ["source", "pixels", "transform"] {
        let harness = Harness::start_with_config(Duration::from_secs(10), false, |runtime| {
            match bound {
                "source" => runtime.processing.max_source_bytes = 1,
                "pixels" => runtime.processing.max_decoded_pixels = 11, // fixture is 4 × 3
                "transform" => runtime.processing.max_transform_peak_bytes = 1,
                _ => unreachable!(),
            }
        })
        .await;
        for transport in TRANSPORTS {
            let source = source("inline-image-bound");
            mock_storage().seed_blob(&source, png_bytes());
            let reply = harness.create(transport, &source, &[2]).await;
            assert_eq!(
                reply.code,
                Code::Internal,
                "{transport:?}, {bound}: {reply:?}"
            );
            assert!(!mock_storage().has_blob(&destination(&source, 2)));
            assert!(mock_storage()
                .file_calls_for(&destination(&source, 2))
                .is_empty());
            assert!(mock_storage().metadata(&source).is_empty());
        }
        assert!(harness
            .publisher
            .settle(Duration::from_millis(50))
            .await
            .is_empty());
    }
}

#[tokio::test]
async fn both_transports_report_timeout_between_association_writes_without_claiming_rollback() {
    let harness = Harness::start(Duration::from_secs(2)).await;
    for transport in TRANSPORTS {
        let source = source("inline-mid-write-timeout");
        let bytes = png_bytes();
        mock_storage().seed_blob(&source, bytes.clone());
        let output = destination(&source, 2);
        let (entered, release) =
            mock_storage().gate_metadata_update(&output, THUMBNAIL_METADATA_KEY);
        let mut create = Box::pin(harness.create(transport, &source, &[1, 2, 3]));
        tokio::time::timeout(Duration::from_secs(8), async {
            tokio::select! {
                reply = &mut create => panic!("Create returned before the second metadata write: {reply:?}"),
                arrival = entered => arrival.expect("thumbnail-side write must arrive"),
            }
        }).await.expect("association must reach the held second write");
        assert_generated(&source, 1, &bytes);
        assert!(mock_storage().has_blob(&output));
        let partial = mock_storage().metadata(&source);
        assert_eq!(partial.len(), 2);
        assert!(partial
            .values()
            .any(|value| value["thumbnail"]["resource_address"] == output));
        assert!(!mock_storage().has_key(&output, THUMBNAIL_METADATA_KEY));

        let reply = tokio::time::timeout(Duration::from_secs(8), &mut create)
            .await
            .expect("the inline deadline must end the held metadata write");
        assert_eq!(reply.code, Code::Ok, "{transport:?}: {reply:?}");
        assert_eq!(
            reply
                .failed
                .iter()
                .map(|failure| failure.0)
                .collect::<Vec<_>>(),
            vec![2, 3]
        );
        assert!(reply.failed[0].1.contains("timed out"), "{reply:?}");
        assert!(reply.failed[1].1.contains("not attempted"), "{reply:?}");
        assert_eq!(mock_storage().metadata(&source), partial);
        assert!(!mock_storage().has_key(&output, THUMBNAIL_METADATA_KEY));
        assert!(mock_storage()
            .calls_for(&source)
            .iter()
            .all(|call| call.op != MetadataOp::Delete));
        assert!(mock_storage()
            .file_calls_for(&destination(&source, 3))
            .is_empty());
        // This RPC was already issued. Releasing it may still commit remotely;
        // neither timeout nor cancellation is a rollback guarantee.
        let _ = release.send(());
    }
    assert!(harness
        .publisher
        .settle(Duration::from_millis(50))
        .await
        .is_empty());
}

#[tokio::test]
async fn both_transports_forward_headers_through_inline_generation_and_association() {
    for enabled in [false, true] {
        let harness = Harness::start_with_forwarding(Duration::from_secs(10), enabled).await;
        for transport in TRANSPORTS {
            let source = source("inline-forwarding");
            mock_storage().seed_blob(&source, png_bytes());
            let reply = harness.create(transport, &source, &[2]).await;
            assert_eq!(reply.code, Code::Ok, "{transport:?}: {reply:?}");
            assert!(reply.failed.is_empty());
            for address in [&source, &destination(&source, 2)] {
                let file_calls = mock_storage().file_calls_for(address);
                let metadata_calls = mock_storage().calls_for(address);
                assert!(!file_calls.is_empty());
                assert!(!metadata_calls.is_empty());
                for headers in file_calls
                    .iter()
                    .map(|call| &call.headers)
                    .chain(metadata_calls.iter().map(|call| &call.headers))
                {
                    assert_eq!(
                        headers
                            .get("x-request-id")
                            .map(|value| value.to_str().unwrap()),
                        enabled.then_some(REQUEST_ID),
                    );
                    assert_eq!(headers.get_all("authorization").iter().count(), 1);
                }
                for call in file_calls {
                    assert_eq!(
                        call.authorization.as_deref(),
                        Some(if address == &source {
                            "Bearer inline-caller-token"
                        } else {
                            "Bearer test-token"
                        }),
                    );
                }
                assert!(metadata_calls
                    .iter()
                    .all(|call| { call.authorization.as_deref() == Some("Bearer test-token") }));
            }
        }
        assert!(harness
            .publisher
            .settle(Duration::from_millis(50))
            .await
            .is_empty());
    }
}

#[tokio::test]
async fn both_transports_prune_legacy_associations_when_regenerating_inline() {
    let harness = Harness::start(Duration::from_secs(10)).await;
    for transport in TRANSPORTS {
        let source = source("inline-regeneration");
        mock_storage().seed_blob(&source, png_bytes());
        let first = harness.create(transport, &source, &[2, 3]).await;
        assert_eq!(first.code, Code::Ok, "{transport:?}: {first:?}");
        assert!(first.failed.is_empty());
        let metadata = mock_storage().metadata(&source);
        assert_eq!(metadata.len(), 2);
        let mut legacy =
            mock_storage().metadata(&destination(&source, 2))[THUMBNAIL_METADATA_KEY].clone();
        legacy["thumbnail"]["resource_identity"] = json!("legacy-thumbnail-identity");
        legacy["association_target"]["resource_identity"] = json!("legacy-source-identity");
        const LEGACY_KEY: &str = "thumbnail_2x2_PNG_legacy_inline";
        mock_storage().seed(&source, LEGACY_KEY, legacy);

        let repeated = harness.create(transport, &source, &[2]).await;
        assert_eq!(repeated.code, Code::Ok, "{transport:?}: {repeated:?}");
        assert!(repeated.failed.is_empty());
        let remaining = mock_storage().metadata(&source);
        assert!(!remaining.contains_key(LEGACY_KEY));
        assert_eq!(remaining.len(), 2, "other sizes must remain associated");
        assert!(metadata.keys().all(|key| remaining.contains_key(key)));
        let calls = mock_storage().calls_for(&source);
        assert!(calls.iter().any(|call| call.op == MetadataOp::Query));
        assert!(calls.iter().any(|call| call.op == MetadataOp::Delete));
        assert!(mock_storage().has_blob(&destination(&source, 2)));
        assert!(mock_storage().has_blob(&destination(&source, 3)));
    }
    assert!(harness
        .publisher
        .settle(Duration::from_millis(50))
        .await
        .is_empty());
}

#[tokio::test]
async fn both_transports_keep_prune_failures_successful_and_continue_later_outputs() {
    let harness = Harness::start(Duration::from_secs(10)).await;
    for transport in TRANSPORTS {
        for operation in [MetadataOp::Query, MetadataOp::Delete] {
            let source = source("inline-prune-failure");
            let bytes = png_bytes();
            mock_storage().seed_blob(&source, bytes.clone());
            let first = harness.create(transport, &source, &[2]).await;
            assert_eq!(first.code, Code::Ok, "{transport:?}: {first:?}");
            assert!(first.failed.is_empty());
            let legacy =
                mock_storage().metadata(&destination(&source, 2))[THUMBNAIL_METADATA_KEY].clone();
            const LEGACY_KEY: &str = "thumbnail_legacy_inline_prune_failure";
            mock_storage().seed(&source, LEGACY_KEY, legacy);
            mock_storage().fail(
                operation,
                &source,
                (operation == MetadataOp::Delete).then_some(LEGACY_KEY),
                Code::PermissionDenied,
            );

            let reply = harness.create(transport, &source, &[2, 3]).await;
            assert_eq!(
                reply.code,
                Code::Ok,
                "{transport:?}, {operation:?}: {reply:?}"
            );
            assert!(reply.failed.is_empty(), "{reply:?}");
            assert_associated(&source, 2);
            assert_generated(&source, 3, &bytes);
            assert!(mock_storage().has_blob(&destination(&source, 2)));
            assert!(mock_storage().has_key(&source, LEGACY_KEY));
            assert_eq!(mock_storage().metadata(&source).len(), 3);
            assert!(mock_storage()
                .calls_for(&source)
                .iter()
                .any(|call| call.op == operation));

            // A later successful associate can prune the duplicate that the
            // failed best-effort cleanup left, without touching another size.
            mock_storage().clear_faults(&source);
            let retry = harness.create(transport, &source, &[2]).await;
            assert_eq!(retry.code, Code::Ok, "{transport:?}: {retry:?}");
            assert!(retry.failed.is_empty());
            assert!(!mock_storage().has_key(&source, LEGACY_KEY));
            assert_eq!(mock_storage().metadata(&source).len(), 2);
            assert_associated(&source, 2);
            assert_associated(&source, 3);
            assert!(mock_storage().has_blob(&destination(&source, 3)));
        }
    }
    assert!(harness
        .publisher
        .settle(Duration::from_millis(50))
        .await
        .is_empty());
}

#[tokio::test]
async fn both_transports_time_out_during_pruning_without_reversing_committed_writes() {
    let harness = Harness::start(Duration::from_secs(2)).await;
    for transport in TRANSPORTS {
        for successful_prefix in [false, true] {
            let source = source("inline-prune-timeout");
            let bytes = png_bytes();
            mock_storage().seed_blob(&source, bytes.clone());
            let first = harness.create(transport, &source, &[2]).await;
            assert_eq!(first.code, Code::Ok, "{transport:?}: {first:?}");
            assert!(first.failed.is_empty());
            let legacy =
                mock_storage().metadata(&destination(&source, 2))[THUMBNAIL_METADATA_KEY].clone();
            const LEGACY_KEY: &str = "thumbnail_legacy_inline_prune_timeout";
            mock_storage().seed(&source, LEGACY_KEY, legacy);
            let widths = if successful_prefix {
                vec![1, 2, 3]
            } else {
                vec![2, 3]
            };
            let (mut entered, mut release) = mock_storage().gate_metadata_enumeration(&source);
            let mut create = Box::pin(harness.create(transport, &source, &widths));

            if successful_prefix {
                tokio::time::timeout(Duration::from_secs(8), async {
                    tokio::select! {
                        reply = &mut create => panic!("Create returned before first prune: {reply:?}"),
                        arrival = &mut entered => arrival.expect("first prune must arrive"),
                    }
                })
                .await
                .expect("first output must reach pruning");
                assert_generated(&source, 1, &bytes);
                let (next_entered, next_release) =
                    mock_storage().gate_metadata_enumeration(&source);
                release.send(()).unwrap();
                entered = next_entered;
                release = next_release;
            }

            tokio::time::timeout(Duration::from_secs(8), async {
                tokio::select! {
                    reply = &mut create => panic!("Create returned before held prune: {reply:?}"),
                    arrival = entered => arrival.expect("post-write prune must arrive"),
                }
            })
            .await
            .expect("timed output must reach pruning after both metadata writes");
            assert_associated(&source, 2);
            let committed = mock_storage().metadata(&destination(&source, 2));
            let uploaded = mock_storage().blob(&destination(&source, 2)).unwrap();

            let reply = tokio::time::timeout(Duration::from_secs(8), &mut create)
                .await
                .expect("the inline deadline must end the held post-write prune");
            assert_eq!(
                reply.code,
                if successful_prefix {
                    Code::Ok
                } else {
                    Code::Internal
                },
                "{transport:?}: {reply:?}"
            );
            if successful_prefix {
                assert_eq!(
                    reply.failed.iter().map(|entry| entry.0).collect::<Vec<_>>(),
                    vec![2, 3]
                );
                assert!(reply.failed[0].1.contains("timed out"), "{reply:?}");
                assert!(reply.failed[1].1.contains("not attempted"), "{reply:?}");
            }
            assert_associated(&source, 2);
            assert_eq!(mock_storage().metadata(&destination(&source, 2)), committed);
            assert_eq!(
                mock_storage().blob(&destination(&source, 2)).unwrap(),
                uploaded
            );
            assert!(mock_storage().has_key(&source, LEGACY_KEY));
            assert!(mock_storage()
                .calls_for(&source)
                .iter()
                .all(|call| call.op != MetadataOp::Delete));
            assert!(mock_storage()
                .file_calls_for(&destination(&source, 3))
                .is_empty());
            assert_eq!(
                mock_storage()
                    .file_calls_for(&source)
                    .iter()
                    .filter(|call| call.op == FileOp::Read)
                    .count(),
                2 + usize::from(successful_prefix),
                "the later output must not download after expiry"
            );
            let _ = release.send(());
        }
    }
    assert!(harness
        .publisher
        .settle(Duration::from_millis(50))
        .await
        .is_empty());
}

#[tokio::test]
async fn both_transports_preserve_partial_total_and_association_failure_outcomes() {
    let harness = Harness::start(Duration::from_secs(10)).await;
    let bytes = png_bytes();
    for transport in TRANSPORTS {
        for (association_failure, all_failed) in [(false, false), (false, true), (true, false)] {
            let source = source("inline-failure");
            mock_storage().seed_blob(&source, bytes.clone());
            for width in if all_failed { vec![2, 3, 4] } else { vec![3] } {
                let address = destination(&source, width);
                if association_failure {
                    mock_storage().fail(MetadataOp::Update, &address, None, Code::InvalidArgument);
                } else {
                    mock_storage().fail_file(FileOp::Write, &address, Code::Unavailable);
                }
            }
            let reply = harness.create(transport, &source, &[2, 3, 4]).await;
            assert_eq!(
                reply.code,
                if all_failed { Code::Internal } else { Code::Ok },
                "{reply:?}"
            );
            if !all_failed {
                assert_eq!(
                    reply.failed.iter().map(|entry| entry.0).collect::<Vec<_>>(),
                    vec![3]
                );
                assert!(!reply.failed[0].1.is_empty());
                assert_generated(&source, 2, &bytes);
                assert_generated(&source, 4, &bytes); // Ordinary failures do not stop later outputs.
            }
            let failed_address = destination(&source, 3);
            assert!(!mock_storage().has_key(&failed_address, THUMBNAIL_METADATA_KEY));
            // Association failure preserves the uploaded blob; failed Write does not create one.
            assert_eq!(
                mock_storage().has_blob(&failed_address),
                association_failure
            );
            assert!(!mock_storage()
                .metadata(&source)
                .values()
                .any(|value| value["thumbnail"]["resource_address"] == failed_address));
        }
    }
    assert!(harness
        .publisher
        .settle(Duration::from_millis(50))
        .await
        .is_empty());
}

#[tokio::test]
async fn both_transports_preserve_request_stat_and_corrupt_source_errors() {
    let harness = Harness::start(Duration::from_secs(10)).await;
    for transport in TRANSPORTS {
        for code in [
            Code::NotFound,
            Code::Unauthenticated,
            Code::PermissionDenied,
        ] {
            let source = source("inline-stat-fault");
            mock_storage().fail_file(FileOp::Stat, &source, code);
            assert_eq!(harness.create(transport, &source, &[2]).await.code, code);
            assert!(mock_storage()
                .file_calls_for(&source)
                .iter()
                .all(|call| call.op == FileOp::Stat));
        }
        let invalid = source("inline-invalid");
        assert_eq!(
            harness.create(transport, &invalid, &[0]).await.code,
            Code::InvalidArgument
        );
        assert!(mock_storage().file_calls_for(&invalid).is_empty());
        for read_denied in [false, true] {
            let source = source("inline-source-failure");
            mock_storage().seed_blob(
                &source,
                if read_denied {
                    png_bytes()
                } else {
                    b"not an image".to_vec()
                },
            );
            if read_denied {
                mock_storage().fail_file(FileOp::Read, &source, Code::PermissionDenied);
            }
            // A failure after successful Stat uses output aggregation, not the top-level Stat mapping.
            assert_eq!(
                harness.create(transport, &source, &[2]).await.code,
                Code::Internal
            );
            assert!(mock_storage()
                .file_calls_for(&destination(&source, 2))
                .is_empty());
        }
    }
}

#[tokio::test]
async fn stalled_upload_times_out_and_stops_remaining_outputs_on_both_transports() {
    let harness = Harness::start(Duration::from_secs(2)).await;
    for transport in TRANSPORTS {
        let source = source("inline-stalled-upload");
        let bytes = png_bytes();
        mock_storage().seed_blob(&source, bytes.clone());
        mock_storage().stall_file(FileOp::Write, &destination(&source, 3));
        let reply = tokio::time::timeout(
            Duration::from_secs(8),
            harness.create(transport, &source, &[2, 3, 4]),
        )
        .await
        .expect("the inline attempt timeout must terminate a stalled upload");
        assert_eq!(reply.code, Code::Ok, "{transport:?}: {reply:?}");
        assert_eq!(
            reply.failed.iter().map(|entry| entry.0).collect::<Vec<_>>(),
            vec![3, 4]
        );
        assert!(reply.failed[0].1.contains("timed out"), "{reply:?}");
        assert!(reply.failed[1].1.contains("not attempted"), "{reply:?}");
        assert_generated(&source, 2, &bytes);
        assert!(mock_storage()
            .calls_for(&destination(&source, 3))
            .is_empty());
        assert!(mock_storage()
            .file_calls_for(&destination(&source, 4))
            .is_empty());
        assert_eq!(
            mock_storage()
                .file_calls_for(&source)
                .iter()
                .filter(|call| call.op == FileOp::Read)
                .count(),
            2
        );
    }
}

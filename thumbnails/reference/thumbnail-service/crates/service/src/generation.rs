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

//! Inline execution behind the common generation dispatch hook.

use std::sync::Arc;
use std::time::Duration;
use thumbnail_common::access_log_config::redact_address_for_log;
use thumbnail_common::work_events::{GenerateDispatchError, GenerationExecutor};
use thumbnail_common::{
    store_association, AssociationRequest, AssociationResource, AssociationSpec,
    GenerateWorkMessage, OutboundClients, RuntimeConfigArgs,
};
use thumbnail_image_generation::{GenerationCredentials, Pipeline};
use tokio::sync::Semaphore;

pub struct InlineGeneration {
    pub(crate) runtime: RuntimeConfigArgs,
    pipeline: Pipeline,
    outbound: Arc<OutboundClients>,
    permits: Arc<Semaphore>,
    timeout: Duration,
}

impl InlineGeneration {
    pub fn new(
        outbound: Arc<OutboundClients>,
        runtime: &RuntimeConfigArgs,
    ) -> Result<Self, String> {
        if runtime.processing.max_concurrent_conversions > Semaphore::MAX_PERMITS {
            return Err("MAX_CONCURRENT_CONVERSIONS exceeds semaphore capacity".into());
        }
        // The inline association helper also publishes events in async mode.
        // Suppress its Notification calls even when supplied prebuilt clients.
        let mut clients = (*outbound).clone();
        clients.event_publishing_channel = None;
        clients.event_consumer_channel = None;
        let outbound = Arc::new(clients);
        let timeout = runtime.service.outbound_request_timeout;
        Ok(Self {
            runtime: runtime.clone(),
            pipeline: Pipeline::new(outbound.clone(), runtime.processing.clone(), timeout),
            outbound,
            permits: Arc::new(Semaphore::new(
                runtime.processing.max_concurrent_conversions,
            )),
            timeout,
        })
    }
}

#[tonic::async_trait]
impl GenerationExecutor for InlineGeneration {
    async fn process(
        &self,
        message: GenerateWorkMessage,
        auth_token: &str,
    ) -> Result<String, GenerateDispatchError> {
        let deadline = tokio::time::sleep(self.timeout);
        // The destination is known before upload. A timed-out Write may have
        // committed remotely even when no response confirmed it locally.
        let destination = &message.destination_resource_address;
        let mut upload_confirmed = false;
        let attempt = async {
            let permit = Arc::new(
                self.permits
                    .clone()
                    .acquire_owned()
                    .await
                    .map_err(|e| GenerateDispatchError::Inline(e.to_string()))?,
            );
            let write_token = self
                .outbound
                .get_auth_token()
                .map_err(|e| GenerateDispatchError::Inline(e.to_string()))?;
            let output = self
                .pipeline
                .process(
                    &message.source,
                    &message.specification,
                    destination,
                    GenerationCredentials {
                        read_token: auth_token,
                        write_token: &write_token,
                    },
                    Some(permit.clone()),
                )
                .await
                .map_err(|e| GenerateDispatchError::Inline(e.to_string()))?;
            upload_confirmed = true;
            let spec = message.specification;
            let association = AssociationRequest {
                target_kind: message.target_type,
                thumbnail: AssociationResource {
                    resource_address: output.destination_resource_address.clone(),
                    resource_identity: Some(output.resource_identity),
                },
                association_target: AssociationResource {
                    resource_address: message.source.resource_address,
                    resource_identity: message.source.resource_identity,
                },
                specification: Some(AssociationSpec::ImageToImage {
                    width: spec.width,
                    height: spec.height,
                    encoding_format: spec.encoding_format,
                    transform_type: spec.transform_type,
                    crop_strategy: spec.crop_strategy,
                    quality: Some(f64::from(spec.quality)),
                    preserve_aspect_ratio: Some(spec.preserve_aspect_ratio),
                }),
            };
            if let Err(error) =
                store_association(&association, &write_token, self.outbound.clone()).await
            {
                tracing::error!(destination = %redact_address_for_log(destination),
                    failure = ?error.failure(), retryable = error.is_retryable(),
                    "Thumbnail upload confirmed but association unconfirmed; blob may remain unassociated");
                return Err(GenerateDispatchError::Inline(error.to_string()));
            }
            drop(permit);
            Ok(output.destination_resource_address)
        };
        // Prefer expiry when it and a stage completion become ready together,
        // so that completion cannot start another stage after the deadline.
        let result = tokio::select! {
            biased;
            _ = deadline => Err(GenerateDispatchError::InlineTimeout),
            result = attempt => result,
        };
        if matches!(result, Err(GenerateDispatchError::InlineTimeout)) {
            tracing::error!(destination = %redact_address_for_log(destination), upload_confirmed,
                "Inline generation timed out; issued Storage writes may persist without a complete association");
        }
        result
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use thumbnail_common::test_fixtures::{
        init_test_runtime_config,
        mock_storage_server::{mock_storage, unique_test_address},
    };
    use thumbnail_common::work_events::{
        build_generate_message, GenerateMessageParams, WorkResource,
    };

    fn capacity_fixture(
        timeout: Duration,
    ) -> (InlineGeneration, GenerateWorkMessage, String, String) {
        let mut runtime = init_test_runtime_config("inline-capacity-test").clone();
        runtime.service.synchronous_mode = true;
        runtime.processing.max_concurrent_conversions = 1;
        runtime.service.outbound_request_timeout = timeout;
        let mut outbound = OutboundClients::for_tests();
        outbound.storage_channel = tonic::transport::Endpoint::from_shared(format!(
            "http://{}",
            runtime.endpoints.storage_grpc_endpoint
        ))
        .unwrap()
        .connect_lazy();
        let executor = InlineGeneration::new(Arc::new(outbound), &runtime).unwrap();
        let source = unique_test_address("capacity-source");
        let destination = unique_test_address("capacity-destination");
        let specification =
            thumbnail_common::converters::create_processing_spec_with(&runtime, 64, 64);
        let message = build_generate_message(GenerateMessageParams {
            source: WorkResource::file(&source, &source),
            destination_resource_address: &destination,
            target_type: thumbnail_common::AssociationTargetKind::File,
            specification: &specification,
        })
        .unwrap();
        (executor, message, source, destination)
    }

    fn seed_image(source: &str) {
        let image = image::DynamicImage::new_rgba8(4, 3);
        let mut bytes = std::io::Cursor::new(Vec::new());
        image.write_to(&mut bytes, image::ImageFormat::Png).unwrap();
        mock_storage().seed_blob(source, bytes.into_inner());
    }

    #[tokio::test]
    async fn inline_generation_diagnostics_redact_addresses_and_omit_the_storage_identity() {
        use crate::http::tests::{captured_logs, test_log_writer};
        use thumbnail_common::test_fixtures::mock_storage_server::MetadataOp;
        use thumbnail_common::test_fixtures::tracing_capture;
        use tracing::instrument::WithSubscriber as _;
        use tracing_subscriber::fmt::format::FmtSpan;

        let (mut executor, mut message, source, destination) =
            capacity_fixture(Duration::from_secs(10));
        let signed = format!(
            "{}?sig=private-signature#private-fragment",
            destination.replacen("https://", "https://private-user:private-password@", 1)
        );
        message.destination_resource_address = signed.clone();
        message.source.resource_address = format!(
            "{}?sig=private-source-signature#private-source-fragment",
            source.replacen(
                "https://",
                "https://private-source-user:private-source-password@",
                1
            )
        );
        let identity = format!("private-opaque-identity-{source}");
        message.source.resource_identity = Some(identity.clone());
        message.specification.transform_type = thumbnail_common::TransformType::Fit;
        message.specification.crop_strategy = thumbnail_common::CropStrategy::Smart;
        let logs = Arc::new(std::sync::Mutex::new(Vec::new()));
        let dispatch = tracing_capture::dispatch(
            tracing_subscriber::fmt()
                .with_ansi(false)
                .with_max_level(tracing::Level::DEBUG)
                .with_span_events(FmtSpan::NEW)
                .with_writer(test_log_writer(logs.clone()))
                .finish(),
        );
        let occupied = executor.permits.clone().acquire_owned().await.unwrap();
        executor.timeout = Duration::ZERO;
        let result = executor
            .process(message.clone(), "caller-token")
            .with_subscriber(dispatch.clone())
            .await;
        assert!(matches!(result, Err(GenerateDispatchError::InlineTimeout)));
        drop(occupied);

        executor.timeout = Duration::from_secs(10);
        // Only a Read with the complete opaque identity can find these bytes.
        seed_image(&identity);
        mock_storage().fail(MetadataOp::Update, &signed, None, tonic::Code::Internal);
        let result = executor
            .process(message, "caller-token")
            .with_subscriber(dispatch)
            .await;
        assert!(matches!(result, Err(GenerateDispatchError::Inline(_))));
        assert!(mock_storage().has_blob(&signed));

        let captured = captured_logs(&logs);
        assert!(
            !captured.contains("private-"),
            "inline generation exposed a signed address or opaque identity"
        );
        for diagnostic in [
            "thumbnail.download",
            "Resolved thumbnail conversion specification",
        ] {
            assert!(
                captured
                    .lines()
                    .any(|line| line.contains(diagnostic) && line.contains(&source)),
                "missing sanitized source on {diagnostic}"
            );
        }
        let timeout = captured
            .lines()
            .find(|line| line.contains("Inline generation timed out"))
            .expect("missing timeout diagnostic");
        assert!(timeout.contains("upload_confirmed=false"));
        for diagnostic in [
            "Inline generation timed out",
            "association unconfirmed",
            "Resolved thumbnail conversion specification",
            "Smart crop strategy does not apply",
            "Converted thumbnail",
            "thumbnail.upload",
            "Wrote thumbnail object to storage",
        ] {
            let event = captured
                .lines()
                .find(|line| line.contains(diagnostic))
                .unwrap_or_else(|| panic!("missing diagnostic: {diagnostic}"));
            assert!(event.contains(&destination), "{diagnostic}");
            assert!(!event.contains("private-"), "{diagnostic}");
        }
    }

    #[tokio::test]
    async fn signed_source_reaches_stat_on_both_transports_and_template_failures_are_safe_to_log() {
        use crate::http::tests::{captured_logs, test_app_state, test_log_writer};
        use proto::thumbnail_service_server::ThumbnailService as _;
        use thumbnail_common::test_fixtures::{mock_storage_server::FileOp, tracing_capture};
        use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha as proto;
        use tracing::instrument::WithSubscriber as _;

        let (mut executor, _, base, _) = capacity_fixture(Duration::from_secs(10));
        executor.runtime.thumbnail_path.thumbnail_path_template =
            "{resource_path}/.thumbs/{width}x{height}/{resource_filename}.auto.{output_encoding}"
                .parse()
                .unwrap();
        let executor = Arc::new(executor);
        // Stat succeeds on this address, but the template cannot extract a filename.
        let signed = format!(
            "{}/?sig=private-signature#private-fragment",
            base.replacen("https://", "https://private-user:private-password@", 1)
        );
        seed_image(&signed);
        let logs = Arc::new(std::sync::Mutex::new(Vec::new()));
        let dispatch = tracing_capture::dispatch(
            tracing_subscriber::fmt()
                .with_ansi(false)
                .with_max_level(tracing::Level::DEBUG)
                .with_writer(test_log_writer(logs.clone()))
                .finish(),
        );
        let state = crate::http::AppState {
            runtime: Box::leak(Box::new(executor.runtime.clone())),
            outbound: executor.outbound.clone(),
            generation: Some(executor.clone()),
            ..test_app_state()
        };
        let mut headers = axum::http::HeaderMap::new();
        headers.insert("authorization", "Bearer caller-token".parse().unwrap());
        let rest = crate::http::create_thumbnails_handler(
            axum::extract::State(state),
            headers,
            Ok(axum::Json(crate::http::CreateThumbnailsRequest {
                resource_address: signed.clone(),
                specifications: None,
            })),
        )
        .with_subscriber(dispatch.clone())
        .await;
        assert_eq!(rest.status(), axum::http::StatusCode::BAD_GATEWAY);

        let grpc = crate::grpc::ThumbnailServiceImpl {
            outbound: executor.outbound.clone(),
            generation: Some(executor),
        };
        let mut request = tonic::Request::new(proto::CreateThumbnailsRequest {
            resource_address: signed.clone(),
            specifications: vec![],
        });
        request
            .metadata_mut()
            .insert("authorization", "Bearer caller-token".parse().unwrap());
        let err = grpc
            .create_thumbnails(request)
            .with_subscriber(dispatch)
            .await
            .unwrap_err();
        assert_eq!(err.code(), tonic::Code::Internal);
        assert_eq!(
            mock_storage()
                .file_calls_for(&signed)
                .iter()
                .filter(|call| call.op == FileOp::Stat)
                .count(),
            2
        );
        let captured = captured_logs(&logs);
        for event in [
            "create_thumbnails: initiating thumbnail generation",
            "grpc create_thumbnails: initiating thumbnail generation",
            "stat_file_object: resolved identity",
            "Failed to dispatch caller-requested generate work",
        ] {
            assert!(
                captured
                    .lines()
                    .any(|line| line.contains(event) && line.contains(&base)),
                "missing {event}"
            );
        }
        assert!(
            !captured.contains("private-"),
            "an API diagnostic exposed the signed source"
        );
    }

    #[tokio::test]
    async fn output_capacity_is_retained_until_association_finishes() {
        use thumbnail_common::storage::association::THUMBNAIL_METADATA_KEY;
        let (executor, message, source, destination) = capacity_fixture(Duration::from_secs(10));
        seed_image(&source);
        let (entered, release) =
            mock_storage().gate_metadata_update(&destination, THUMBNAIL_METADATA_KEY);
        let attempt = executor.process(message, "caller-token");
        tokio::pin!(attempt);
        tokio::time::timeout(Duration::from_secs(5), async {
            tokio::select! {
                result = &mut attempt => panic!("attempt finished before association gate: {result:?}"),
                arrival = entered => arrival.unwrap(),
            }
        }).await.expect("association must reach its second write");
        assert!(mock_storage().has_blob(&destination));
        assert_eq!(
            executor.permits.available_permits(),
            0,
            "association still owns the output slot"
        );
        release.send(()).unwrap();
        assert_eq!(
            tokio::time::timeout(Duration::from_secs(5), &mut attempt)
                .await
                .unwrap()
                .unwrap(),
            destination
        );
        assert_eq!(executor.permits.available_permits(), 1);
    }

    #[tokio::test]
    async fn metadata_writes_and_pruning_consume_the_same_output_budget() {
        use thumbnail_common::storage::association::THUMBNAIL_METADATA_KEY;
        let (executor, message, source, destination) = capacity_fixture(Duration::from_secs(2));
        seed_image(&source);
        let (write_entered, release_write) =
            mock_storage().gate_metadata_update(&destination, THUMBNAIL_METADATA_KEY);
        let (prune_entered, release_prune) = mock_storage().gate_metadata_enumeration(&source);
        let attempt = executor.process(message, "caller-token");
        tokio::pin!(attempt);
        tokio::time::timeout(Duration::from_secs(5), async {
            tokio::select! {
                result = &mut attempt => panic!("attempt finished before held write: {result:?}"),
                arrival = write_entered => arrival.unwrap(),
            }
        })
        .await
        .expect("metadata write must arrive");
        // Deliberately spend part of the budget at a known stage. The gate,
        // not the timer, establishes which stage the attempt has reached.
        tokio::time::sleep(Duration::from_secs(1)).await;
        release_write.send(()).unwrap();
        tokio::time::timeout(Duration::from_secs(1), async {
            tokio::select! {
                result = &mut attempt => panic!("attempt finished before pruning: {result:?}"),
                arrival = prune_entered => arrival.unwrap(),
            }
        })
        .await
        .expect("both metadata writes must finish before the held prune");
        let result = tokio::time::timeout(Duration::from_millis(1500), &mut attempt)
            .await
            .expect("pruning must not receive a fresh two-second budget");
        assert!(matches!(result, Err(GenerateDispatchError::InlineTimeout)));
        assert!(mock_storage().has_key(&destination, THUMBNAIL_METADATA_KEY));
        let _ = release_prune.send(());
    }

    #[tokio::test]
    async fn timed_out_inline_conversion_keeps_its_actual_pipeline_permit() {
        struct ReleaseOnDrop(Option<std::sync::mpsc::Sender<()>>);
        impl Drop for ReleaseOnDrop {
            fn drop(&mut self) {
                if let Some(sender) = self.0.take() {
                    let _ = sender.send(());
                }
            }
        }

        let (mut executor, message, source, destination) =
            capacity_fixture(Duration::from_secs(10));
        seed_image(&source);
        let (entered_tx, entered_rx) = tokio::sync::oneshot::channel();
        let entered_tx = std::sync::Mutex::new(Some(entered_tx));
        let (release_tx, release_rx) = std::sync::mpsc::channel();
        let release_rx = std::sync::Mutex::new(release_rx);
        let release = ReleaseOnDrop(Some(release_tx));
        executor
            .pipeline
            .set_before_conversion_hook_for_tests(Arc::new(move || {
                entered_tx.lock().unwrap().take().unwrap().send(()).unwrap();
                release_rx
                    .lock()
                    .unwrap()
                    .recv_timeout(Duration::from_secs(10))
                    .expect("test must release the blocking conversion even on assertion failure");
            }));
        let attempt = executor.process(message, "caller-token");
        tokio::pin!(attempt);
        tokio::time::timeout(Duration::from_secs(5), async {
            tokio::select! {
                result = &mut attempt => panic!("attempt finished before conversion rendezvous: {result:?}"),
                arrival = entered_rx => arrival.unwrap(),
            }
        }).await.expect("real Pipeline must enter blocking conversion");
        // Allow startup slack on a loaded runner, then expire the deadline
        // deterministically only after the real converter holds the permit.
        tokio::time::pause();
        tokio::time::advance(Duration::from_secs(11)).await;
        let result = tokio::time::timeout(Duration::from_secs(5), &mut attempt)
            .await
            .unwrap();
        tokio::time::resume();
        assert!(matches!(result, Err(GenerateDispatchError::InlineTimeout)));
        assert_eq!(
            executor.permits.available_permits(),
            0,
            "dropping the waiter must not free a running converter's slot"
        );
        assert!(mock_storage().file_calls_for(&destination).is_empty());
        drop(release);
        let recovered = tokio::time::timeout(
            Duration::from_secs(5),
            executor.permits.clone().acquire_owned(),
        )
        .await
        .expect("the converter must release its slot on exit")
        .unwrap();
        drop(recovered);
        assert_eq!(executor.permits.available_permits(), 1);
        assert!(
            mock_storage().file_calls_for(&destination).is_empty(),
            "a timed-out waiter must not resume upload"
        );
    }

    #[tokio::test]
    async fn capacity_wait_expires_without_starting_storage_work() {
        let (executor, message, source, destination) = capacity_fixture(Duration::from_millis(50));
        let occupied = executor.permits.clone().acquire_owned().await.unwrap();
        let result = tokio::time::timeout(
            Duration::from_secs(2),
            executor.process(message, "caller-token"),
        )
        .await
        .expect("the output deadline must include capacity waiting");
        assert!(matches!(result, Err(GenerateDispatchError::InlineTimeout)));
        assert!(mock_storage().file_calls_for(&source).is_empty());
        assert!(mock_storage().file_calls_for(&destination).is_empty());
        assert_eq!(executor.permits.available_permits(), 0);
        drop(occupied);
        assert_eq!(executor.permits.available_permits(), 1);
    }

    #[tokio::test(start_paused = true)]
    async fn expiry_wins_over_simultaneously_available_capacity() {
        // Make the attempt immediately fail once capacity is released, rather
        // than returning Pending on network I/O under either poll order. Repeat
        // to expose randomized selection if deadline priority is removed.
        for _ in 0..32 {
            let (mut executor, message, source, _) = capacity_fixture(Duration::from_millis(50));
            executor.outbound = Arc::new(OutboundClients::for_tests_without_credentials());
            let occupied = executor.permits.clone().acquire_owned().await.unwrap();
            let attempt = executor.process(message, "caller-token");
            tokio::pin!(attempt);
            assert!(futures::poll!(attempt.as_mut()).is_pending());
            tokio::time::advance(Duration::from_millis(100)).await;
            drop(occupied);
            assert!(matches!(
                attempt.await,
                Err(GenerateDispatchError::InlineTimeout)
            ));
            assert!(mock_storage().file_calls_for(&source).is_empty());
        }
    }

    #[tokio::test]
    async fn capacity_wait_and_read_share_one_deadline() {
        use thumbnail_common::test_fixtures::mock_storage_server::FileOp;
        let (executor, message, source, destination) = capacity_fixture(Duration::from_secs(2));
        mock_storage().stall_file(FileOp::Read, &source);
        let occupied = executor.permits.clone().acquire_owned().await.unwrap();
        let attempt = tokio::spawn(async move { executor.process(message, "caller-token").await });
        tokio::time::sleep(Duration::from_secs(1)).await;
        drop(occupied);
        // A reset at download would allow another two seconds here.
        let result = tokio::time::timeout(Duration::from_millis(1500), attempt)
            .await
            .expect("capacity waiting must consume the same output budget")
            .unwrap();
        assert!(matches!(result, Err(GenerateDispatchError::InlineTimeout)));
        assert!(mock_storage()
            .file_calls_for(&source)
            .iter()
            .any(|call| call.op == FileOp::Read));
        assert!(mock_storage().file_calls_for(&destination).is_empty());
    }
}

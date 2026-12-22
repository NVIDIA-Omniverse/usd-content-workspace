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

//! Download, convert and upload one resolved image specification.
//!
//! Callers keep request/delivery validation, credentials, association and outcome
//! policy. Conversion still consumes its owned source and uses the existing
//! converter unchanged. Each invocation makes one attempt without retries.

mod failure;
pub use failure::FailureClass;

use std::sync::Arc;
use std::time::Duration;

use thumbnail_common::access_log_config::redact_address_for_log;
use thumbnail_common::spec_enums::{CropStrategy, EncodingFormat, TransformType};
use thumbnail_common::storage::{read_object, write_object, StorageIoError};
use thumbnail_common::work_events::{ResolvedGenerateSpec, WorkResource};
use thumbnail_common::{OutboundClients, ProcessingLimitsArgs};
use thumbnail_convert::{
    ConversionError, ConversionFailureClass, CropStrategy as ConvertCropStrategy, DecodeLimits,
    ImageSpec, OutputFormat, Transform,
};
use tokio::sync::OwnedSemaphorePermit;
use tracing::{debug, Instrument as _};

/// Source and destination authorization can differ for an inline request.
pub struct GenerationCredentials<'a> {
    pub read_token: &'a str,
    pub write_token: &'a str,
}

/// A confirmed upload, ready for the caller's existing association path.
#[derive(Debug)]
pub struct GeneratedThumbnail {
    pub destination_resource_address: String,
    pub resource_identity: String,
}

/// Existing worker classification, without deciding an acknowledgement or API status.
#[derive(Debug, thiserror::Error)]
#[error("{detail}")]
pub struct GenerationError {
    pub class: FailureClass,
    pub retryable: bool,
    pub detail: String,
}

impl GenerationError {
    fn new(retryable: bool, class: FailureClass, detail: impl std::fmt::Display) -> Self {
        Self {
            class,
            retryable,
            detail: detail.to_string(),
        }
    }
}

pub struct Pipeline {
    outbound: Arc<OutboundClients>,
    limits: DecodeLimits,
    timeout: Duration,
    #[cfg(feature = "test-utils")]
    before_conversion_hook: Option<Arc<dyn Fn() + Send + Sync>>,
}

impl Pipeline {
    pub fn new(
        outbound: Arc<OutboundClients>,
        processing: ProcessingLimitsArgs,
        timeout: Duration,
    ) -> Self {
        Self {
            outbound,
            limits: DecodeLimits {
                max_source_bytes: processing.max_source_bytes,
                max_decoded_pixels: processing.max_decoded_pixels,
                max_transform_peak_bytes: processing.max_transform_peak_bytes,
            },
            timeout,
            #[cfg(feature = "test-utils")]
            before_conversion_hook: None,
        }
    }

    /// Coordinate tests inside the real blocking conversion, before decoding.
    #[cfg(feature = "test-utils")]
    pub fn set_before_conversion_hook_for_tests(&mut self, hook: Arc<dyn Fn() + Send + Sync>) {
        self.before_conversion_hook = Some(hook);
    }

    /// Process already validated source/destination/specification values.
    ///
    /// The caller retains its permit through association. A clone passed here
    /// also remains owned by blocking conversion if its async waiter is dropped.
    pub async fn process(
        &self,
        source: &WorkResource,
        specification: &ResolvedGenerateSpec,
        destination: &str,
        credentials: GenerationCredentials<'_>,
        conversion_permit: Option<Arc<OwnedSemaphorePermit>>,
    ) -> Result<GeneratedThumbnail, GenerationError> {
        let source_identity = source.resource_identity.as_deref().unwrap_or_default();
        let log_source = redact_address_for_log(&source.resource_address);

        let source_bytes = match read_object(
            &self.outbound,
            source_identity,
            credentials.read_token,
            self.limits.max_source_bytes,
            self.timeout,
        )
        .instrument(tracing::info_span!(
            "thumbnail.download",
            source = %log_source,
        ))
        .await
        {
            Ok(bytes) => bytes,
            Err(error) => {
                let class = match error {
                    // Usually a deleted object racing its own CREATE event, and
                    // a different problem from storage being unreachable.
                    StorageIoError::NotFound => FailureClass::SourceMissing,
                    // Caught during the transfer only because that is the
                    // cheapest place to notice it. It is the same bound the
                    // conversion library enforces on bytes it is handed, so it
                    // carries the same label wherever it happens to fire —
                    // otherwise one condition reports as two.
                    StorageIoError::SourceTooLarge { .. } => FailureClass::Decode,
                    // Nothing to do with storage: the token could not be turned
                    // into a header at all.
                    StorageIoError::AuthHeaders(_) => FailureClass::Credential,
                    // `MissingWriteIdentity` cannot arise on a read; it is here
                    // to keep the match exhaustive, so a new variant has to be
                    // classified rather than defaulting into this bucket.
                    StorageIoError::UnsupportedRedirect
                    | StorageIoError::MissingWriteIdentity
                    | StorageIoError::Rpc { .. } => FailureClass::Download,
                };
                tracing::Span::current()
                    .record("otel.status_code", "ERROR")
                    .record("otel.status_message", class.as_label());
                return Err(GenerationError::new(error.is_retryable(), class, error));
            }
        };

        // Conversion is CPU-bound and would otherwise stall this task's whole
        // runtime thread while other conversions wait for their turn on it.
        let spec = convert_spec(specification);
        let log_destination = redact_address_for_log(destination);
        debug!(
            destination = %log_destination,
            source = %log_source,
            transform = ?spec.transform,
            crop_strategy = ?spec.crop,
            target_width = spec.width,
            target_height = spec.height,
            preserve_aspect_ratio = spec.preserve_aspect_ratio,
            "Resolved thumbnail conversion specification"
        );
        if spec.crop == ConvertCropStrategy::Smart
            && !matches!(spec.transform, Transform::Crop | Transform::ScaleAndCrop)
        {
            debug!(
                destination = %log_destination,
                transform = ?spec.transform,
                crop_strategy = ?spec.crop,
                "Smart crop strategy does not apply to selected transform; smartcrop2 will not run"
            );
        }
        let limits = self.limits;
        let convert_span = tracing::info_span!(
            "thumbnail.convert",
            width = spec.width,
            height = spec.height,
            format = ?spec.format,
            transform = ?spec.transform,
        );
        #[cfg(feature = "test-utils")]
        let before_conversion_hook = self.before_conversion_hook.clone();
        let converted = run_conversion(conversion_permit, move || {
            let _guard = convert_span.entered();
            #[cfg(feature = "test-utils")]
            if let Some(hook) = before_conversion_hook {
                hook();
            }
            thumbnail_convert::convert(source_bytes, &spec, &limits)
        })
        .await?;

        debug!(
            destination = %log_destination,
            bytes = converted.len(),
            "Converted thumbnail"
        );

        let thumbnail_identity = match write_object(
            &self.outbound,
            destination,
            converted,
            credentials.write_token,
            self.timeout,
        )
        .instrument(tracing::info_span!(
            "thumbnail.upload",
            destination = %log_destination,
        ))
        .await
        {
            Ok(identity) => identity,
            Err(error) => {
                let class = match error {
                    StorageIoError::AuthHeaders(_) => FailureClass::Credential,
                    _ => FailureClass::Upload,
                };
                tracing::Span::current()
                    .record("otel.status_code", "ERROR")
                    .record("otel.status_message", class.as_label());
                return Err(GenerationError::new(error.is_retryable(), class, error));
            }
        };

        Ok(GeneratedThumbnail {
            destination_resource_address: destination.to_string(),
            resource_identity: thumbnail_identity,
        })
    }
}

// Keep capacity with the executing CPU work, not just its response future.
async fn run_conversion(
    permit: Option<Arc<OwnedSemaphorePermit>>,
    convert: impl FnOnce() -> Result<Vec<u8>, ConversionError> + Send + 'static,
) -> Result<Vec<u8>, GenerationError> {
    match tokio::task::spawn_blocking(move || {
        let _permit = permit;
        convert()
    })
    .await
    {
        Ok(Ok(bytes)) => Ok(bytes),
        Ok(Err(error)) => {
            tracing::Span::current()
                .record("otel.status_code", "ERROR")
                .record("otel.status_message", "conversion failed");
            Err(error.into())
        }
        // A panicked decode is a bug, not a property of the input, so it
        // is worth one more delivery on a healthy replica.
        Err(join_error) => {
            tracing::Span::current()
                .record("otel.status_code", "ERROR")
                .record("otel.status_message", "conversion panicked");
            Err(GenerationError::new(true, FailureClass::Decode, join_error))
        }
    }
}

impl From<ConversionError> for GenerationError {
    fn from(error: ConversionError) -> Self {
        // Every conversion failure is a property of the bytes or the specification,
        // so all of them are permanent. Only the label differs — and it maps one to
        // one, because an encode failure means the requested output format could not
        // be written, which is a different thing to investigate than bytes that
        // would not decode.
        let class = match error.failure_class() {
            ConversionFailureClass::Specification => FailureClass::Validation,
            ConversionFailureClass::UnsupportedFormat => FailureClass::UnsupportedFormat,
            ConversionFailureClass::Bounds | ConversionFailureClass::Decode => FailureClass::Decode,
            ConversionFailureClass::Encode => FailureClass::Encode,
        };
        Self::new(false, class, error)
    }
}

/// Map the contract's specification onto the conversion crate's own.
///
/// Exhaustive by construction: a new variant in `thumbnail-common` breaks this
/// build rather than silently falling through to a default, which is the whole
/// reason the conversion crate declares its own enums instead of sharing these.
fn convert_spec(spec: &ResolvedGenerateSpec) -> ImageSpec {
    ImageSpec {
        width: spec.width,
        height: spec.height,
        format: match spec.encoding_format {
            EncodingFormat::Png => OutputFormat::Png,
            EncodingFormat::Jpeg => OutputFormat::Jpeg,
            EncodingFormat::Gif => OutputFormat::Gif,
            EncodingFormat::Webp => OutputFormat::Webp,
        },
        transform: match spec.transform_type {
            TransformType::Square => Transform::Square,
            TransformType::ScaleByWidth => Transform::ScaleByWidth,
            TransformType::ScaleByHeight => Transform::ScaleByHeight,
            TransformType::Crop => Transform::Crop,
            TransformType::Fit => Transform::Fit,
            TransformType::ScaleAndCrop => Transform::ScaleAndCrop,
            TransformType::Thumbnail => Transform::Thumbnail,
            TransformType::Resize => Transform::Resize,
        },
        crop: match spec.crop_strategy {
            CropStrategy::Center => ConvertCropStrategy::Center,
            CropStrategy::Top => ConvertCropStrategy::Top,
            CropStrategy::Bottom => ConvertCropStrategy::Bottom,
            CropStrategy::Left => ConvertCropStrategy::Left,
            CropStrategy::Right => ConvertCropStrategy::Right,
            CropStrategy::TopLeft => ConvertCropStrategy::TopLeft,
            CropStrategy::TopRight => ConvertCropStrategy::TopRight,
            CropStrategy::BottomLeft => ConvertCropStrategy::BottomLeft,
            CropStrategy::BottomRight => ConvertCropStrategy::BottomRight,
            CropStrategy::Smart => ConvertCropStrategy::Smart,
        },
        quality: spec.quality,
        preserve_aspect_ratio: spec.preserve_aspect_ratio,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn spec_with(transform: TransformType, crop: CropStrategy) -> ResolvedGenerateSpec {
        ResolvedGenerateSpec {
            width: 64,
            height: 64,
            encoding_format: EncodingFormat::Png,
            transform_type: transform,
            crop_strategy: crop,
            quality: 85,
            preserve_aspect_ratio: true,
        }
    }

    /// Every contract transform and crop direction has a conversion counterpart.
    /// A gap here would be a silent substitution, which the spec forbids.
    #[test]
    fn every_transform_and_crop_strategy_maps() {
        let transforms = [
            (TransformType::Square, Transform::Square),
            (TransformType::ScaleByWidth, Transform::ScaleByWidth),
            (TransformType::ScaleByHeight, Transform::ScaleByHeight),
            (TransformType::Crop, Transform::Crop),
            (TransformType::Fit, Transform::Fit),
            (TransformType::ScaleAndCrop, Transform::ScaleAndCrop),
            (TransformType::Thumbnail, Transform::Thumbnail),
            (TransformType::Resize, Transform::Resize),
        ];
        for (contract, expected) in transforms {
            assert_eq!(
                convert_spec(&spec_with(contract, CropStrategy::Center)).transform,
                expected,
                "{contract} must map to a conversion transform"
            );
        }

        let crops = [
            (CropStrategy::Center, ConvertCropStrategy::Center),
            (CropStrategy::Top, ConvertCropStrategy::Top),
            (CropStrategy::Bottom, ConvertCropStrategy::Bottom),
            (CropStrategy::Left, ConvertCropStrategy::Left),
            (CropStrategy::Right, ConvertCropStrategy::Right),
            (CropStrategy::TopLeft, ConvertCropStrategy::TopLeft),
            (CropStrategy::TopRight, ConvertCropStrategy::TopRight),
            (CropStrategy::BottomLeft, ConvertCropStrategy::BottomLeft),
            (CropStrategy::BottomRight, ConvertCropStrategy::BottomRight),
            // The shipped chart default, and the one this loop used to skip.
            (CropStrategy::Smart, ConvertCropStrategy::Smart),
        ];
        for (contract, expected) in crops {
            assert_eq!(
                convert_spec(&spec_with(TransformType::Crop, contract)).crop,
                expected,
                "{contract} must map to a crop anchor"
            );
        }
    }

    #[test]
    fn every_output_encoding_maps() {
        for (contract, expected) in [
            (EncodingFormat::Png, OutputFormat::Png),
            (EncodingFormat::Jpeg, OutputFormat::Jpeg),
            (EncodingFormat::Gif, OutputFormat::Gif),
            (EncodingFormat::Webp, OutputFormat::Webp),
        ] {
            let mut spec = spec_with(TransformType::Resize, CropStrategy::Center);
            spec.encoding_format = contract;
            assert_eq!(convert_spec(&spec).format, expected);
        }
    }

    #[test]
    fn shared_startup_defaults_match_existing_converter_limits() {
        let args = ProcessingLimitsArgs::default();
        assert_eq!(args.max_concurrent_conversions, 2);
        assert_eq!(
            args.max_source_bytes,
            DecodeLimits::DEFAULT_MAX_SOURCE_BYTES
        );
        assert_eq!(
            args.max_decoded_pixels,
            DecodeLimits::DEFAULT_MAX_DECODED_PIXELS
        );
        assert_eq!(
            args.max_transform_peak_bytes,
            DecodeLimits::DEFAULT_MAX_TRANSFORM_PEAK_BYTES
        );
    }

    #[tokio::test]
    async fn a_conversion_panic_retains_the_retryable_decode_class() {
        let error = run_conversion(None, || panic!("scripted conversion panic"))
            .await
            .expect_err("a panic must become the existing retryable decode failure");
        assert!(error.retryable);
        assert_eq!(error.class, FailureClass::Decode);
        assert!(error.detail.contains("scripted conversion panic"));
    }

    #[tokio::test]
    async fn a_dropped_waiter_keeps_capacity_until_blocking_conversion_exits() {
        let semaphore = Arc::new(tokio::sync::Semaphore::new(1));
        let permit = Arc::new(semaphore.clone().acquire_owned().await.unwrap());
        let (started_tx, started_rx) = tokio::sync::oneshot::channel();
        let (release_tx, release_rx) = std::sync::mpsc::channel();
        let waiter = tokio::spawn(run_conversion(Some(permit), move || {
            started_tx.send(()).unwrap();
            release_rx.recv().unwrap();
            Ok(vec![1])
        }));
        started_rx.await.unwrap();
        waiter.abort();
        assert!(waiter.await.unwrap_err().is_cancelled());
        assert!(
            semaphore.clone().try_acquire_owned().is_err(),
            "dropping the response must not release a running converter's slot"
        );
        release_tx.send(()).unwrap();
        let _released = tokio::time::timeout(Duration::from_secs(1), semaphore.acquire_owned())
            .await
            .expect("conversion exit must release capacity")
            .unwrap();
    }
}

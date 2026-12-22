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

//! Validate, convert, upload, associate — and return what happened.
//!
//! The pipeline never decides an acknowledgement. It returns a [`WorkOutcome`]
//! and the consumer maps that onto the ack stream, which is what lets the same
//! classification drive a metric label today and an HTTP status code when the
//! synchronous mode lands.
//!
//! It also makes exactly one attempt. There is no in-process retry loop and no
//! Celery-style `max_retries` countdown: a retryable failure returns immediately
//! and the delivery comes back through the redelivery mechanism in `consumer.rs`.
//! Retrying here would hold a conversion slot while the dependency is down,
//! which is the opposite of what a bounded worker should do under stress.

use std::sync::Arc;
use std::time::Instant;

use prost_types::Struct;
use thumbnail_common::access_log_config::redact_address_for_log;
use thumbnail_common::work_events::{
    canonicalize_address, is_absolute_address, set_remote_parent, GenerateMessageRejection,
    GenerateWorkMessage,
};
use thumbnail_common::OutboundClients;
use thumbnail_image_generation::{GenerationCredentials, Pipeline as ImagePipeline};
use tracing::{error, info, Instrument as _};

use crate::associate::associate_thumbnail;
use crate::config::WorkerArgs;
use crate::outcome::{FailureClass, WorkOutcome};

/// What the consumer needs from the pipeline.
///
/// A trait so the consume loop — the acknowledgement matrix, the in-flight
/// bound, the recycle — can be tested against a scripted processor rather than
/// against real storage and a real conversion. The consumer's job is delivery
/// bookkeeping, and that is worth testing without dragging image decoding into
/// it.
#[async_trait::async_trait]
pub trait MessageProcessor: Send + Sync {
    async fn process(&self, message: &Struct) -> WorkOutcome;
}

/// Everything one conversion needs, built once at startup.
pub struct Pipeline {
    pub args: WorkerArgs,
    pub outbound: Arc<OutboundClients>,
    pub thumbnail_service: tonic::transport::Channel,
    /// Shared with the consume loop, which records terminal outcomes.
    ///
    /// The pipeline needs it for one thing the outcome cannot express: whether a
    /// failure left an uploaded blob behind. `WorkOutcome` carries a class, and
    /// the `associate` class is the same either side of the upload.
    pub metrics: Arc<crate::metrics::WorkerMetrics>,
}

#[async_trait::async_trait]
impl MessageProcessor for Pipeline {
    async fn process(&self, message: &Struct) -> WorkOutcome {
        // Spelled as a path call, not `self.process(..)`. Both resolve to the
        // inherent method — inherent wins over trait in method resolution — but
        // the receiver form turns into unbounded recursion the moment anyone
        // renames or removes `Pipeline::process`, and no test would catch it:
        // the unit tests call the inherent method directly and the consumer
        // tests drive this trait through a scripted double, so this body is
        // only ever executed in production.
        Pipeline::process(self, message).await
    }
}

impl Pipeline {
    /// Process one generate message.
    ///
    /// Validation runs before anything heavy: a message that cannot produce a
    /// thumbnail should not cost a storage read, let alone a decode.
    ///
    /// Each delivery emits a `thumbnail.generate` span with child spans for
    /// download, convert, upload, and associate. The span is opened after parsing
    /// so destination and source are available as span fields, and it continues
    /// the publisher's trace when the message carries one — so the conversion,
    /// which is where nearly all the elapsed time goes, lands in the trace of the
    /// request or storage event that asked for it. Without a usable context it
    /// roots its own trace, exactly as it did before.
    pub async fn process(&self, message: &Struct) -> WorkOutcome {
        let started = Instant::now();

        let message = match GenerateWorkMessage::from_struct(message) {
            Ok(message) => message,
            Err(rejection) => return rejection_outcome(rejection),
        };
        let destination = message.destination_resource_address.clone();

        let span = tracing::info_span!(
            "thumbnail.generate",
            destination = %redact_address_for_log(&destination),
            source = %redact_address_for_log(&message.source.resource_address),
            // Filled in at the end so Tempo shows ok/error on the root span.
            "otel.status_code" = tracing::field::Empty,
            "otel.status_message" = tracing::field::Empty,
        );
        set_remote_parent(
            &span,
            message.traceparent.as_deref(),
            message.tracestate.as_deref(),
        );
        thumbnail_common::forward::scope(
            message.forwarded_headers.clone(),
            self.run(&message, destination, started),
        )
        .instrument(span)
        .await
    }

    async fn run(
        &self,
        message: &GenerateWorkMessage,
        destination: String,
        started: Instant,
    ) -> WorkOutcome {
        if let Err(outcome) = self.validate(message) {
            tracing::Span::current()
                .record("otel.status_code", "ERROR")
                .record("otel.status_message", "validation failed");
            return outcome;
        }

        // Its own class: a credential failure says nothing about this message,
        // and every conversion fails the same way while it lasts. Counted as
        // `decode` it would look like a sudden epidemic of corrupt images.
        let auth_token = match self.outbound.get_auth_token() {
            Ok(token) => token,
            Err(error) => {
                tracing::Span::current()
                    .record("otel.status_code", "ERROR")
                    .record("otel.status_message", "credential error");
                return classified(
                    error.is_retryable(),
                    FailureClass::Credential,
                    destination,
                    error,
                );
            }
        };

        let generated = match ImagePipeline::new(
            self.outbound.clone(),
            self.args.processing.clone(),
            self.args.outbound_request_timeout,
        )
        .process(
            &message.source,
            &message.specification,
            &destination,
            GenerationCredentials {
                read_token: &auth_token,
                write_token: &auth_token,
            },
            None,
        )
        .await
        {
            Ok(generated) => generated,
            Err(error) => {
                return classified(error.retryable, error.class, destination, error.detail)
            }
        };
        let thumbnail_identity = generated.resource_identity;

        if let Err(error) = associate_thumbnail(
            self.thumbnail_service.clone(),
            self.outbound.interceptor.clone(),
            &self.outbound.refresher,
            message,
            &thumbnail_identity,
            self.args.outbound_request_timeout,
        )
        .instrument(tracing::info_span!(
            "thumbnail.associate",
            destination = %redact_address_for_log(&destination),
        ))
        .await
        {
            tracing::Span::current()
                .record("otel.status_code", "ERROR")
                .record("otel.status_message", "associate failed");

            // The upload has already happened by this point. A retryable failure
            // withholds the acknowledgement, so a redelivery will overwrite the
            // same destination and eventually associate it — nothing is stranded.
            // A permanent one acknowledges, so nothing will ever retry, and the
            // blob sits at the destination with no metadata pointing at it.
            //
            // The storage-deleted sweep cannot reclaim it: that sweep enumerates
            // `thumbnail_*` metadata on the *source*, and this blob has no such
            // entry. So it is unreferenced and unenumerable, which is the
            // combination that makes it accumulate silently.
            //
            // Recorded rather than deleted, deliberately. Deleting would mean
            // acting on the assumption that the association definitely did not
            // happen, and a permanent transport error cannot tell "the service
            // rejected this" from "the service committed it and the response was
            // lost". In the second case a delete would break a live association —
            // strictly worse than an orphan, which the next regeneration of the
            // same destination overwrites anyway.
            let detail = error.log_detail();
            if !error.is_retryable() {
                self.metrics.blob_orphaned();
                error!(
                    destination = %redact_address_for_log(&destination),
                    %detail,
                    "Uploaded thumbnail is orphaned: associate failed permanently, so the \
                     delivery is acknowledged and nothing will retry. The blob is not \
                     referenced by any association metadata and the storage-deleted sweep \
                     cannot find it; reconcile from this address."
                );
            }

            return classified(
                error.is_retryable(),
                FailureClass::Associate,
                destination,
                detail,
            );
        }

        info!(
            destination = %redact_address_for_log(&destination),
            source = %redact_address_for_log(&message.source.resource_address),
            elapsed_ms = started.elapsed().as_millis(),
            "Thumbnail generated and associated"
        );
        tracing::Span::current().record("otel.status_code", "OK");
        WorkOutcome::Succeeded { destination }
    }

    /// Checks that are cheap and can only fail permanently, run before the
    /// source is fetched.
    /// Checks about *this worker's* ability to do the work, as distinct from the
    /// contract checks `GenerateWorkMessage::from_struct` has already applied —
    /// the processor gate, dimension bounds, and quality range among them.
    fn validate(&self, message: &GenerateWorkMessage) -> Result<(), WorkOutcome> {
        let destination = message.destination_resource_address.as_str();

        if message
            .source
            .resource_identity
            .as_deref()
            .is_none_or(|identity| identity.trim().is_empty())
        {
            return Err(WorkOutcome::permanent(
                FailureClass::Validation,
                destination,
                "source resource_identity is required to read the source object",
            ));
        }

        if destination.trim().is_empty() {
            return Err(WorkOutcome::permanent(
                FailureClass::Validation,
                destination,
                "destination_resource_address is required",
            ));
        }
        if !is_absolute_address(destination) {
            return Err(WorkOutcome::permanent(
                FailureClass::Validation,
                destination,
                "destination_resource_address must be an absolute storage address",
            ));
        }

        // Normalized on both sides: a source spelled with an explicit default
        // port or a mixed-case host names the same object as its canonical form,
        // and a raw string comparison would let the thumbnail overwrite its own
        // source. The publisher checks this too; the worker is the last line
        // before the write.
        if canonicalize_address(destination)
            == canonicalize_address(&message.source.resource_address)
        {
            return Err(WorkOutcome::permanent(
                FailureClass::Validation,
                destination,
                "destination_resource_address resolves to the source address",
            ));
        }

        Ok(())
    }
}

fn classified(
    retryable: bool,
    class: FailureClass,
    destination: String,
    detail: impl std::fmt::Display,
) -> WorkOutcome {
    if retryable {
        WorkOutcome::retryable(class, destination, detail)
    } else {
        WorkOutcome::permanent(class, destination, detail)
    }
}

/// A message that would not parse or would not satisfy the contract. Only a
/// *newer* schema version is preserved; everything else is bad input no
/// redelivery improves.
fn rejection_outcome(rejection: GenerateMessageRejection) -> WorkOutcome {
    let withhold = rejection.withholds_ack();
    // All generate-queue messages are IMAGE_TO_IMAGE; MANUAL specs never enter
    // the queue, so there is no separate UnsupportedProcessor class here.
    let class = FailureClass::Validation;
    // The destination is unknown for a message that did not parse, which is
    // itself worth saying in the log rather than leaving blank.
    let destination = "<unparsed generate message>".to_string();
    classified(withhold, class, destination, rejection)
}

#[cfg(test)]
mod tests {
    use super::*;
    use thumbnail_convert::{ConversionError, OutputFormat};

    fn conversion_outcome(error: ConversionError, destination: String) -> WorkOutcome {
        let error = thumbnail_image_generation::GenerationError::from(error);
        classified(error.retryable, error.class, destination, error.detail)
    }

    /// Conversion failures never withhold an acknowledgement: none of them
    /// improves on a redelivery, and a decode bomb that kept its delivery would
    /// crash-loop the replacement replica.
    #[test]
    fn every_conversion_failure_is_permanent() {
        let cases = [
            ConversionError::EmptySource,
            ConversionError::UnrecognizedSourceFormat,
            ConversionError::SourceTooLarge {
                actual: 10,
                limit: 5,
            },
            ConversionError::PixelBudgetExceeded {
                width: 10,
                height: 10,
                pixels: 100,
                limit: 10,
            },
            ConversionError::Decode("corrupt".to_string()),
            ConversionError::InvalidSpecification("zero width".to_string()),
        ];

        for error in cases {
            let outcome = conversion_outcome(error, "https://storage.example/t.png".to_string());
            assert!(
                outcome.should_ack(),
                "a conversion failure must acknowledge, got {outcome:?}"
            );
        }
    }

    #[test]
    fn an_unsupported_source_format_is_labelled_as_such() {
        let outcome = conversion_outcome(
            ConversionError::UnrecognizedSourceFormat,
            "https://storage.example/t.png".to_string(),
        );

        assert_eq!(
            outcome.failure_class(),
            Some(FailureClass::UnsupportedFormat)
        );
    }

    /// Bytes that will not decode and an output format that will not encode are
    /// different things to investigate, so they do not share a label. Folding
    /// the second into the first is what made `decode` a bucket.
    #[test]
    fn an_encode_failure_is_not_reported_as_a_decode_failure() {
        let encode = conversion_outcome(
            ConversionError::Encode {
                format: OutputFormat::Gif,
                reason: "too many colours".to_string(),
            },
            "https://storage.example/t.gif".to_string(),
        );
        let decode = conversion_outcome(
            ConversionError::Decode("truncated".to_string()),
            "https://storage.example/t.png".to_string(),
        );

        assert_eq!(encode.failure_class(), Some(FailureClass::Encode));
        assert_eq!(decode.failure_class(), Some(FailureClass::Decode));
    }

    /// A rolling deploy must not have an old replica discard work it simply does
    /// not understand yet.
    #[test]
    fn a_newer_schema_version_withholds_the_ack() {
        let outcome = rejection_outcome(GenerateMessageRejection::NewerSchemaVersion {
            received: 2,
            supported: 1,
        });

        assert!(!outcome.should_ack());
    }

    #[test]
    fn a_malformed_message_is_permanent() {
        let outcome = rejection_outcome(GenerateMessageRejection::MissingSchemaVersion);

        assert!(outcome.should_ack());
        assert_eq!(outcome.failure_class(), Some(FailureClass::Validation));
    }
}

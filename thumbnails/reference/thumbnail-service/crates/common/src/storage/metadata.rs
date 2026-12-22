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

//! Storage service metadata operations.

use crate::current_runtime_config;
use crate::resource::canonicalize_resource_address;
use crate::utils;
use futures_util::StreamExt as _;
use std::future::Future;
use std::time::Duration;
use storage_proto::nvidia::omniverse::storage::metadata::v1alpha as metadata_proto;
use storage_proto::nvidia::omniverse::storage::metadata::v1alpha::metadata_service_client::MetadataServiceClient;
use thiserror::Error;
use tonic::{Code, Status};
use tracing::{debug, info, warn};

/// Why a storage metadata call failed.
///
/// Authentication and authorization failures are kept apart from `Failed` so a
/// transport can give the caller an actionable status instead of an upstream fault.
#[derive(Debug, Error, Clone)]
pub enum StorageMetadataError {
    #[error("storage metadata key was not found")]
    NotFound,
    #[error("{0}")]
    Unauthenticated(String),
    #[error("{0}")]
    PermissionDenied(String),
    /// Existing metadata cannot be preserved completely for compensation.
    /// Retrying the same stored value cannot repair this failure.
    #[error("stored metadata value cannot be restored")]
    InvalidSnapshot,
    #[error("{0}")]
    Failed(String),
}

impl StorageMetadataError {
    fn from_status(status: &Status) -> Self {
        let message = storage_status_to_message(status);
        match status.code() {
            Code::NotFound => Self::NotFound,
            Code::Unauthenticated => Self::Unauthenticated(message),
            Code::PermissionDenied => Self::PermissionDenied(message),
            _ => Self::Failed(message),
        }
    }

    /// As [`Self::from_status`], but an absent key is its own outcome. Only removal
    /// treats absence as meaningful: an already-removed key makes a retry idempotent.
    fn from_removal_status(status: &Status) -> Self {
        match status.code() {
            Code::NotFound => Self::NotFound,
            _ => Self::from_status(status),
        }
    }
}

/// The resolved state of one request in a metadata delete batch.
#[derive(Debug)]
pub enum StorageMetadataBatchEntryOutcome {
    /// Storage explicitly reported success, including idempotent `NOT_FOUND`.
    Succeeded,
    /// Storage explicitly reported a non-idempotent per-entry failure.
    Failed(StorageMetadataError),
    /// The response stream ended before this request received a result.
    Unresolved,
}

/// Per-entry outcomes collected from a delete-batch stream and any error that ended it.
#[derive(Debug)]
pub struct StorageMetadataBatchOutcome {
    /// One entry for each request, in request order.
    pub entries: Vec<StorageMetadataBatchEntryOutcome>,
    pub terminal_error: Option<StorageMetadataError>,
}

fn is_retryable_storage_status(status: &Status) -> bool {
    matches!(
        status.code(),
        Code::Unavailable | Code::DeadlineExceeded | Code::ResourceExhausted | Code::Aborted
    )
}

fn classify_auth_failure(status: &Status) -> Option<&'static str> {
    match status.code() {
        Code::Unauthenticated => Some("authentication token appears expired or invalid"),
        Code::PermissionDenied => Some("caller is not authorized for this storage operation"),
        _ => None,
    }
}

fn storage_status_to_message(status: &Status) -> String {
    if let Some(auth_reason) = classify_auth_failure(status) {
        format!("Storage service call failed: {} ({})", status, auth_reason)
    } else {
        format!("Storage service call failed: {}", status)
    }
}

fn exponential_backoff_delay(
    initial_delay: Duration,
    max_delay: Duration,
    attempt: u32,
) -> Duration {
    let multiplier = 2u32.saturating_pow(attempt.saturating_sub(1));
    initial_delay.saturating_mul(multiplier).min(max_delay)
}

async fn call_storage_with_retry_typed<T, F, Fut, RetryFn>(
    operation: &str,
    max_attempts: u32,
    initial_delay: Duration,
    max_delay: Duration,
    mut should_retry: RetryFn,
    mut call: F,
) -> Result<T, Status>
where
    F: FnMut() -> Fut,
    Fut: Future<Output = Result<T, Status>>,
    RetryFn: FnMut(&Status) -> bool,
{
    // max_attempts >= 1 and initial_delay/max_delay > 0 are enforced by clap
    // at parse time (StorageRetryArgs), so the values here are already
    // valid — no runtime clamping needed. A max_delay below initial_delay is
    // still possible (clap can't express that cross-field relationship) but
    // is harmless: exponential_backoff_delay's `.min(max_delay)` just caps
    // every retry at that (smaller) value instead of growing.
    for attempt in 1..=max_attempts {
        match call().await {
            Ok(value) => return Ok(value),
            Err(status) => {
                if attempt >= max_attempts || !should_retry(&status) {
                    return Err(status);
                }

                let delay = exponential_backoff_delay(initial_delay, max_delay, attempt);
                // DEBUG, not WARN, and the level is the point. Since MR 211 the
                // outbound client trace layer emits its own unconditional WARN
                // (`rpc.client.call.exception`, with the error chain) for every
                // failed attempt on this path, and this builder re-creates the
                // channel per attempt, so a storage outage was producing two WARN
                // lines per attempt where it used to produce one — roughly double
                // the volume at exactly the moment someone is reading the logs.
                //
                // What this line adds over the layer's is the attempt number and
                // the backoff, which is detail worth having while the retry may
                // still succeed and not worth a WARN until it has not. The
                // exhaustion case above returns the status to a caller that logs
                // it, so nothing about a genuinely failed operation goes quiet.
                debug!(
                    "[RETRY] {} attempt {}/{} failed: {}. Retrying in {:?}",
                    operation, attempt, max_attempts, status, delay
                );
                tokio::time::sleep(delay).await;
            }
        }
    }

    unreachable!("retry loop should return on success or terminal failure")
}

async fn call_storage_with_retry<T, F, Fut>(
    operation: &str,
    call: F,
) -> Result<T, StorageMetadataError>
where
    F: FnMut() -> Fut,
    Fut: Future<Output = Result<T, Status>>,
{
    let retry = &current_runtime_config().storage_retry;
    call_storage_with_retry_typed(
        operation,
        retry.storage_metadata_max_retries,
        retry.storage_metadata_initial_delay,
        retry.storage_metadata_max_delay,
        is_retryable_storage_status,
        call,
    )
    .await
    .map_err(|status| StorageMetadataError::from_status(&status))
}

/// Get all user metadata keys+values for a storage resource.
pub async fn get_all_storage_metadata(
    resource_address: &str,
    auth_token: &str,
) -> Result<Vec<(String, serde_json::Value)>, StorageMetadataError> {
    let user_metadata = get_all_storage_metadata_values(resource_address, auth_token).await?;

    let mut out = Vec::with_capacity(user_metadata.len());
    for (key, meta) in user_metadata {
        let json_value = meta
            .value
            .as_ref()
            .map(crate::utils::prost_to_json_value)
            .unwrap_or(serde_json::Value::Null);
        out.push((key, json_value));
    }
    Ok(out)
}

/// Get all metadata in its protobuf wire representation for internal readers that
/// already parse `prost_types::Value` and should share the same channel/retry policy.
/// Collect a complete stream per attempt: callers must never read or delete from
/// a prefix whose later pages failed.
pub(crate) async fn get_all_storage_metadata_values(
    resource_address: &str,
    auth_token: &str,
) -> Result<
    std::collections::HashMap<String, metadata_proto::UserMetadataValue>,
    StorageMetadataError,
> {
    let resource_address = canonicalize_resource_address(resource_address);
    let request_timeout = current_runtime_config()
        .storage_channel
        .storage_grpc_request_timeout;
    call_storage_with_retry("QueryMetadata", || {
        query_metadata_attempt(resource_address.clone(), auth_token, request_timeout)
    })
    .await
}

async fn query_metadata_attempt(
    resource_address: String,
    auth_token: &str,
    request_timeout: Duration,
) -> Result<std::collections::HashMap<String, metadata_proto::UserMetadataValue>, Status> {
    // Endpoint timeouts end when response headers arrive. One local deadline
    // must cover connecting, opening the response, and draining every page.
    // Keeping it inside the retry closure drops this attempt's entire partial
    // collection on expiry and gives the next attempt a fresh budget and map.
    tokio::time::timeout(request_timeout, async {
        let channel = super::create_traced_storage_channel()
            .await
            .map_err(Status::unavailable)?;
        let mut client = MetadataServiceClient::new(channel);

        let mut request = tonic::Request::new(metadata_proto::QueryMetadataRequest {
            resource_location: Some(metadata_resource_location(resource_address)?),
            namespace: None,
        });
        super::add_auth_headers(&mut request, auth_token).map_err(Status::internal)?;
        let mut stream = client.query_metadata(request).await?.into_inner();
        let mut metadata = std::collections::HashMap::new();
        let mut received_page = false;
        loop {
            let page = stream.message().await.map_err(|status| {
                // Callers treat initial NOT_FOUND as an absent resource. A
                // failed stream after any page cannot safely mean absence.
                if received_page && status.code() == Code::NotFound {
                    Status::internal(format!(
                        "QueryMetadata ended with NOT_FOUND after a response page: {status}"
                    ))
                } else {
                    status
                }
            })?;
            let Some(page) = page else { break };
            received_page = true;
            for entry in page.results {
                // Match Storage's unary adapter: entries lacking metadata
                // are omitted, but a present value is preserved verbatim.
                if let Some(value) = entry.user_metadata {
                    metadata.insert(entry.user_metadata_key, value);
                }
            }
        }
        Ok(metadata)
    })
    .await
    .map_err(|_| Status::deadline_exceeded("QueryMetadata attempt deadline exceeded"))?
}

/// Preserve the resource-kind selection of Storage's legacy URI adapter. Inspect
/// the encoded path/query without reserializing the URI or decoding query names.
fn metadata_resource_location(uri: String) -> Result<metadata_proto::ResourceLocation, Status> {
    use metadata_proto::resource_location::Resource;
    use storage_proto::nvidia::omniverse::storage::{
        filefolder::v1alpha::FolderAddress, fileobject::v1alpha::ResourceIdentity,
    };

    // Canonicalization intentionally preserves input it cannot parse. The old
    // Storage URI adapter rejected that input before accessing metadata; direct
    // QueryMetadata must not turn it into an empty successful collection.
    reqwest::Url::parse(&uri).map_err(|_| Status::invalid_argument("resource URI is invalid"))?;
    if uri
        .split_once('#')
        .is_some_and(|(_, fragment)| fragment.contains('#'))
    {
        return Err(Status::invalid_argument("resource URI is invalid"));
    }
    let bytes = uri.as_bytes();
    for (index, byte) in bytes.iter().copied().enumerate() {
        let valid = if byte == b'%' {
            // WHATWG URL parsing permits stray percent signs, whereas the
            // legacy RFC URI parser requires two hex digits per escape.
            bytes.get(index + 1).is_some_and(u8::is_ascii_hexdigit)
                && bytes.get(index + 2).is_some_and(u8::is_ascii_hexdigit)
        } else {
            byte.is_ascii_alphanumeric() || b"-._~:/?#[]@!$&'()*+,;=".contains(&byte)
        };
        if !valid {
            return Err(Status::invalid_argument("resource URI is invalid"));
        }
    }

    let without_fragment = uri.split('#').next().unwrap_or(&uri);
    let (base, query) = without_fragment
        .split_once('?')
        .map_or((without_fragment, None), |(base, query)| {
            (base, Some(query))
        });
    let after_scheme = base.split_once(':').map_or(base, |(_, tail)| tail);
    let path = after_scheme
        .strip_prefix("//")
        .map_or(after_scheme, |authority| {
            authority.find('/').map_or("", |index| &authority[index..])
        });
    let resource = if path.is_empty() {
        Resource::FolderAddress(FolderAddress { uri })
    } else if query.is_some_and(|query| query.split('&').any(|param| param.starts_with("etag="))) {
        Resource::ResourceIdentity(ResourceIdentity {
            encoded_identity: uri,
        })
    } else if path.ends_with('/') || path.ends_with("%2F") || path.ends_with("%2f") {
        Resource::FolderAddress(FolderAddress { uri })
    } else {
        Resource::ResourceAddress(uri)
    };
    Ok(metadata_proto::ResourceLocation {
        resource: Some(resource),
    })
}

/// Read exactly one key before an association overwrite, preserving numeric types
/// and rejecting any snapshot that could not be restored in full.
pub(crate) async fn get_storage_metadata_value(
    resource_address: &str,
    key: &str,
    auth_token: &str,
) -> Result<Option<serde_json::Value>, StorageMetadataError> {
    let resource_address = canonicalize_resource_address(resource_address);
    let response = call_storage_with_retry("GetMetadata (single key)", || {
        let resource_address = resource_address.clone();
        async move {
            let channel = super::create_traced_storage_channel()
                .await
                .map_err(Status::unavailable)?;
            let mut client = MetadataServiceClient::new(channel);
            let mut request = tonic::Request::new(metadata_proto::GetMetadataRequest {
                uri: resource_address,
                user_metadata_keys: vec![key.to_string()],
            });
            super::add_auth_headers(&mut request, auth_token).map_err(Status::internal)?;
            Ok(client.get_metadata(request).await?.into_inner())
        }
    })
    .await?;
    response
        .user_metadata
        .get(key)
        .map(|meta| {
            meta.value
                .as_ref()
                .and_then(crate::thumbnails::parsing::protobuf_value_to_json_strict)
                .ok_or(StorageMetadataError::InvalidSnapshot)
        })
        .transpose()
}

/// Update metadata for a storage resource.
pub async fn update_storage_metadata(
    resource_address: &str,
    key: &str,
    value: &serde_json::Value,
    auth_token: &str,
) -> Result<(), StorageMetadataError> {
    let resource_address = canonicalize_resource_address(resource_address);
    let prost_value = utils::json_to_prost_value(value)
        .map_err(|e| StorageMetadataError::Failed(format!("Failed to convert metadata: {e}")))?;

    call_storage_with_retry("UpdateMetadata", || {
        let prost_value = prost_value.clone();
        let resource_address = resource_address.clone();
        async move {
            let channel = super::create_traced_storage_channel()
                .await
                .map_err(Status::unavailable)?;
            let mut client = MetadataServiceClient::new(channel);

            let mut request = tonic::Request::new(metadata_proto::UpdateMetadataRequest {
                uri: resource_address,
                user_metadata_key: key.to_string(),
                user_metadata: Some(prost_value),
                expected_etag: None,
            });
            super::add_auth_headers(&mut request, auth_token).map_err(Status::internal)?;
            client.update_metadata(request).await?;
            Ok(())
        }
    })
    .await
}

/// Remove multiple metadata keys in a single batch RPC.
///
/// Each entry is a `(resource_address, metadata_key)` pair. `NOT_FOUND` per-entry is
/// treated as success — the key is already gone, so retrying the full batch is safe.
///
/// Returns `Ok(outcome)` once the response stream is established. The outcome preserves
/// explicit successes, non-`NOT_FOUND` per-entry failures, unresolved request indices,
/// and any error that later terminates the stream. Returns `Err` when the request fails
/// before a response stream is established.
pub async fn remove_storage_metadata_batch(
    deletions: &[(&str, &str)],
    auth_token: &str,
) -> Result<StorageMetadataBatchOutcome, StorageMetadataError> {
    use metadata_proto::{
        batch_error_entry::Code as BatchCode, delete_metadata_batch_response_entry::Outcome,
        resource_location::Resource, DeleteMetadataBatchRequest, DeleteMetadataBatchRequestEntry,
        ResourceLocation,
    };

    let requests = deletions
        .iter()
        .map(|(address, key)| DeleteMetadataBatchRequestEntry {
            resource_location: Some(ResourceLocation {
                resource: Some(Resource::ResourceAddress(canonicalize_resource_address(
                    address,
                ))),
            }),
            user_metadata_key: key.to_string(),
            expected_etag: None,
            namespace: None,
        })
        .collect();

    let channel = super::create_traced_storage_channel()
        .await
        .map_err(|e| StorageMetadataError::Failed(format!("Failed to connect to storage: {e}")))?;

    let mut client = MetadataServiceClient::new(channel);

    let mut request = tonic::Request::new(DeleteMetadataBatchRequest { requests });
    super::add_auth_headers(&mut request, auth_token).map_err(StorageMetadataError::Failed)?;

    let mut stream = client
        .delete_metadata_batch(request)
        .await
        .map_err(|status| StorageMetadataError::from_status(&status))?
        .into_inner();

    let mut entries: Vec<StorageMetadataBatchEntryOutcome> = (0..deletions.len())
        .map(|_| StorageMetadataBatchEntryOutcome::Unresolved)
        .collect();
    let terminal_error = loop {
        let Some(msg) = stream.next().await else {
            break None;
        };
        let msg = match msg {
            Ok(msg) => msg,
            Err(status) => break Some(StorageMetadataError::from_status(&status)),
        };

        for response_entry in msg.results {
            let request_index = response_entry.request_index as usize;
            let Some(outcome) = entries.get_mut(request_index) else {
                warn!(
                    "DeleteMetadataBatch returned out-of-range request index {} for {} requests",
                    request_index,
                    entries.len()
                );
                continue;
            };

            *outcome = match response_entry.outcome {
                Some(Outcome::Success(_)) => StorageMetadataBatchEntryOutcome::Succeeded,
                Some(Outcome::Error(error)) => {
                    let code = BatchCode::try_from(error.code).unwrap_or(BatchCode::Unspecified);
                    if code == BatchCode::NotFound {
                        StorageMetadataBatchEntryOutcome::Succeeded
                    } else {
                        StorageMetadataBatchEntryOutcome::Failed(StorageMetadataError::Failed(
                            error.message,
                        ))
                    }
                }
                None => {
                    StorageMetadataBatchEntryOutcome::Failed(StorageMetadataError::Failed(format!(
                        "DeleteMetadataBatch returned no outcome for request index {request_index}"
                    )))
                }
            };
        }
    };

    Ok(StorageMetadataBatchOutcome {
        entries,
        terminal_error,
    })
}

/// Remove metadata from a storage resource and classify a missing key explicitly.
pub async fn remove_storage_metadata(
    resource_address: &str,
    key: &str,
    auth_token: &str,
) -> Result<(), StorageMetadataError> {
    let resource_address = canonicalize_resource_address(resource_address);
    info!(
        "[DELETE] Removing metadata for resource {} with key {}",
        crate::access_log_config::redact_address_for_log(&resource_address),
        key
    );
    let retry = &current_runtime_config().storage_retry;
    match call_storage_with_retry_typed(
        "DeleteMetadata",
        retry.storage_metadata_max_retries,
        retry.storage_metadata_initial_delay,
        retry.storage_metadata_max_delay,
        is_retryable_storage_status,
        || {
            let resource_address = resource_address.clone();
            async move {
                let channel = super::create_traced_storage_channel()
                    .await
                    .map_err(Status::unavailable)?;
                let mut client = MetadataServiceClient::new(channel);

                let mut request = tonic::Request::new(metadata_proto::DeleteMetadataRequest {
                    uri: resource_address,
                    user_metadata_key: key.to_string(),
                    expected_etag: None,
                });
                super::add_auth_headers(&mut request, auth_token).map_err(Status::internal)?;
                client.delete_metadata(request).await?;
                Ok(())
            }
        },
    )
    .await
    {
        Ok(()) => {
            info!(
                "[OK] Successfully removed storage metadata for resource: {}",
                crate::access_log_config::redact_address_for_log(&resource_address)
            );
            Ok(())
        }
        Err(status) => Err(StorageMetadataError::from_removal_status(&status)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_fixtures::mock_storage_server::{
        mock_storage, unique_test_address, MetadataOp,
    };

    #[tokio::test]
    async fn streamed_enumeration_reads_more_than_the_unary_limit() {
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        let address = unique_test_address("streamed-metadata-large");
        for index in 0..125 {
            mock_storage().seed(
                &address,
                &format!("entry-{index:03}"),
                serde_json::json!({"index": index}),
            );
        }
        let metadata = get_all_storage_metadata_values(&address, "test-token")
            .await
            .expect("all streamed pages must be read");
        assert_eq!(metadata.len(), 125);
        assert!(metadata.contains_key("entry-000"));
        assert!(metadata.contains_key("entry-124"));
        assert_eq!(mock_storage().query_requests_for(&address).len(), 1);
    }

    fn query_page(key: &str) -> metadata_proto::QueryMetadataResponse {
        metadata_proto::QueryMetadataResponse {
            results: vec![metadata_proto::QueryMetadataResponseEntry {
                user_metadata_key: key.to_string(),
                user_metadata: Some(metadata_proto::UserMetadataValue {
                    value: Some(
                        utils::json_to_prost_value(&serde_json::json!({"key": key})).unwrap(),
                    ),
                    etag: "page-etag".to_string(),
                }),
            }],
        }
    }

    #[tokio::test]
    async fn query_attempt_deadline_bounds_unanswered_headers() {
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        let address = unique_test_address("query-no-headers");
        mock_storage().stall_metadata(MetadataOp::Query, &address);

        let error = tokio::time::timeout(
            Duration::from_secs(3),
            query_metadata_attempt(address.clone(), "test-token", Duration::from_millis(400)),
        )
        .await
        .expect("the attempt deadline must also bound opening the response")
        .unwrap_err();

        assert_eq!(error.code(), Code::DeadlineExceeded);
        assert_eq!(mock_storage().query_requests_for(&address).len(), 1);
    }

    #[tokio::test]
    async fn query_attempt_deadline_bounds_empty_and_nonempty_stalled_pages() {
        use crate::test_fixtures::mock_storage_server::MetadataQueryStep;

        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        for page in [
            metadata_proto::QueryMetadataResponse { results: vec![] },
            query_page("partial"),
        ] {
            let address = unique_test_address("query-stalled-page");
            mock_storage().queue_metadata_query_steps(
                &address,
                vec![MetadataQueryStep::Page(Ok(page)), MetadataQueryStep::Stall],
            );

            let error = tokio::time::timeout(
                Duration::from_secs(3),
                query_metadata_attempt(address.clone(), "test-token", Duration::from_millis(400)),
            )
            .await
            .expect("receiving a response page must not remove the attempt deadline")
            .unwrap_err();

            assert_eq!(error.code(), Code::DeadlineExceeded);
            assert_eq!(mock_storage().query_requests_for(&address).len(), 1);
        }
    }

    #[tokio::test]
    async fn query_attempt_deadline_is_not_reset_by_each_page() {
        use crate::test_fixtures::mock_storage_server::MetadataQueryStep;

        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        let address = unique_test_address("query-total-budget");
        let mut steps = vec![];
        // Each gap is shorter than the budget, but the complete response is not.
        for index in 0..6 {
            steps.push(MetadataQueryStep::Wait(Duration::from_millis(150)));
            steps.push(MetadataQueryStep::Page(Ok(query_page(&format!(
                "page-{index}"
            )))));
        }
        mock_storage().queue_metadata_query_steps(&address, steps);

        let error = tokio::time::timeout(
            Duration::from_secs(3),
            query_metadata_attempt(address.clone(), "test-token", Duration::from_millis(400)),
        )
        .await
        .expect("one deadline must cover every page in this attempt")
        .expect_err("individually timely pages must not extend the attempt budget");

        assert_eq!(error.code(), Code::DeadlineExceeded);
    }

    #[tokio::test]
    async fn query_attempt_deadline_retries_with_a_fresh_collection() {
        use crate::test_fixtures::mock_storage_server::MetadataQueryStep;

        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        let address = unique_test_address("query-deadline-retry");
        mock_storage().seed(&address, "complete", serde_json::json!({"version": 2}));
        mock_storage().queue_metadata_query_steps(
            &address,
            vec![
                MetadataQueryStep::Page(Ok(query_page("discard-this-attempt"))),
                MetadataQueryStep::Stall,
            ],
        );

        let metadata = tokio::time::timeout(
            Duration::from_secs(3),
            call_storage_with_retry_typed(
                "QueryMetadata",
                2,
                Duration::from_millis(1),
                Duration::from_millis(1),
                is_retryable_storage_status,
                || {
                    query_metadata_attempt(
                        address.clone(),
                        "test-token",
                        Duration::from_millis(400),
                    )
                },
            ),
        )
        .await
        .expect("a deadline must enter the bounded retry path")
        .unwrap();

        assert_eq!(metadata.len(), 1);
        assert!(metadata.contains_key("complete"));
        assert!(!metadata.contains_key("discard-this-attempt"));
        assert_eq!(mock_storage().query_requests_for(&address).len(), 2);
    }

    #[tokio::test]
    async fn streamed_enumeration_deadline_exhaustion_returns_failure_without_a_prefix() {
        use crate::test_fixtures::mock_storage_server::MetadataQueryStep;

        let runtime =
            crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        let address = unique_test_address("query-deadline-exhaustion");
        let attempts = runtime.storage_retry.storage_metadata_max_retries;
        for index in 0..attempts {
            mock_storage().queue_metadata_query_steps(
                &address,
                vec![
                    MetadataQueryStep::Page(Ok(query_page(&format!("partial-{index}")))),
                    MetadataQueryStep::Stall,
                ],
            );
        }
        let guard = runtime.storage_channel.storage_grpc_request_timeout * attempts
            + runtime.storage_retry.storage_metadata_max_delay * attempts
            + Duration::from_secs(5);

        let error = tokio::time::timeout(
            guard,
            get_all_storage_metadata_values(&address, "test-token"),
        )
        .await
        .expect("all stalled attempts must eventually exhaust the retry policy")
        .expect_err("partial response pages must never become a successful collection");

        assert!(matches!(error, StorageMetadataError::Failed(_)));
        assert!(error.to_string().contains("deadline exceeded"));
        assert_eq!(
            mock_storage().query_requests_for(&address).len(),
            attempts as usize
        );
        assert!(mock_storage()
            .calls_for(&address)
            .iter()
            .all(|call| call.op == MetadataOp::Query));
    }

    #[tokio::test]
    async fn streamed_enumeration_resolves_registered_identity_and_preserves_wire_request() {
        use crate::test_fixtures::mock_storage_server::mock_identity_for;
        use metadata_proto::resource_location::Resource;

        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        let address = unique_test_address("query-identity-resolution");
        let identity = mock_identity_for(&address);
        mock_storage().seed_blob(&address, vec![1, 2, 3]);
        mock_storage().seed(&address, "associated", serde_json::json!({"present": true}));

        let metadata = get_all_storage_metadata_values(&identity, "identity-caller-token")
            .await
            .unwrap();

        assert!(metadata.contains_key("associated"));
        let requests = mock_storage().query_requests_for(&address);
        assert_eq!(requests.len(), 1);
        assert_eq!(requests[0].namespace, None);
        assert!(matches!(
            requests[0].resource_location.as_ref().and_then(|location| location.resource.as_ref()),
            Some(Resource::ResourceIdentity(value)) if value.encoded_identity == identity
        ));
        let calls = mock_storage().calls_for(&address);
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].op, MetadataOp::Query);
        assert_eq!(
            calls[0].authorization.as_deref(),
            Some("Bearer identity-caller-token")
        );

        // Address-scoped faults must also apply when the request uses its identity.
        mock_storage().fail(MetadataOp::Query, &address, None, Code::PermissionDenied);
        assert!(matches!(
            get_all_storage_metadata_values(&identity, "identity-caller-token").await,
            Err(StorageMetadataError::PermissionDenied(_))
        ));
    }

    #[tokio::test]
    async fn streamed_enumeration_preserves_wire_values_and_missing_metadata_semantics() {
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        let address = unique_test_address("streamed-wire-values");
        let missing_value = metadata_proto::UserMetadataValue {
            value: None,
            etag: "missing-value-etag".to_string(),
        };
        let invalid_value = metadata_proto::UserMetadataValue {
            value: Some(prost_types::Value { kind: None }),
            etag: "invalid-kind-etag".to_string(),
        };
        mock_storage().queue_metadata_query_stream(
            &address,
            vec![Ok(metadata_proto::QueryMetadataResponse {
                results: vec![
                    metadata_proto::QueryMetadataResponseEntry {
                        user_metadata_key: "absent-metadata".to_string(),
                        user_metadata: None,
                    },
                    metadata_proto::QueryMetadataResponseEntry {
                        user_metadata_key: "missing-value".to_string(),
                        user_metadata: Some(missing_value.clone()),
                    },
                    metadata_proto::QueryMetadataResponseEntry {
                        user_metadata_key: "invalid-kind".to_string(),
                        user_metadata: Some(invalid_value.clone()),
                    },
                ],
            })],
        );
        let metadata = get_all_storage_metadata_values(&address, "test-token")
            .await
            .unwrap();
        assert_eq!(metadata.len(), 2);
        assert_eq!(metadata.get("missing-value"), Some(&missing_value));
        assert_eq!(metadata.get("invalid-kind"), Some(&invalid_value));
        assert!(!metadata.contains_key("absent-metadata"));
    }

    #[tokio::test]
    async fn streamed_enumeration_accepts_empty_stream_and_empty_pages() {
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        let address = unique_test_address("streamed-empty");
        assert!(get_all_storage_metadata_values(&address, "test-token")
            .await
            .unwrap()
            .is_empty());
        mock_storage().queue_metadata_query_stream(
            &address,
            vec![Ok(metadata_proto::QueryMetadataResponse {
                results: vec![],
            })],
        );
        assert!(get_all_storage_metadata_values(&address, "test-token")
            .await
            .unwrap()
            .is_empty());
        assert_eq!(mock_storage().query_requests_for(&address).len(), 2);
    }

    #[tokio::test]
    async fn streamed_enumeration_retries_from_a_fresh_map_and_preserves_caller_headers() {
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        let address = unique_test_address("streamed-retry");
        mock_storage().seed(
            &address,
            "complete-attempt",
            serde_json::json!({"version": 2}),
        );
        mock_storage().queue_metadata_query_stream(
            &address,
            vec![
                Ok(query_page("failed-attempt-only")),
                Err(Code::Unavailable),
            ],
        );
        let mut headers = tonic::codegen::http::HeaderMap::new();
        headers.append("x-stream-test", "first".parse().unwrap());
        headers.append("x-stream-test", "second".parse().unwrap());
        let metadata = crate::forward::scope(
            crate::forward::ForwardedHeaders(headers),
            get_all_storage_metadata_values(&address, "stream-caller-token"),
        )
        .await
        .unwrap();
        assert_eq!(metadata.len(), 1);
        assert!(metadata.contains_key("complete-attempt"));
        assert!(!metadata.contains_key("failed-attempt-only"));
        let calls = mock_storage().calls_for(&address);
        assert_eq!(calls.len(), 2);
        for call in calls {
            assert_eq!(call.op, MetadataOp::Query);
            assert_eq!(
                call.authorization.as_deref(),
                Some("Bearer stream-caller-token")
            );
            assert_eq!(
                call.headers.get("cache-control").unwrap(),
                "no-cache, no-store"
            );
            assert_eq!(
                call.headers
                    .get_all("x-stream-test")
                    .iter()
                    .map(|v| v.to_str().unwrap())
                    .collect::<Vec<_>>(),
                ["first", "second"]
            );
        }
    }

    #[tokio::test]
    async fn streamed_enumeration_rejects_late_errors_and_preserves_auth_classification() {
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        for code in [
            Code::Internal,
            Code::NotFound,
            Code::PermissionDenied,
            Code::Unauthenticated,
        ] {
            let address = unique_test_address("streamed-late-error");
            mock_storage()
                .queue_metadata_query_stream(&address, vec![Ok(query_page("partial")), Err(code)]);
            let error = get_all_storage_metadata_values(&address, "test-token")
                .await
                .unwrap_err();
            match code {
                Code::PermissionDenied => {
                    assert!(matches!(error, StorageMetadataError::PermissionDenied(_)))
                }
                Code::Unauthenticated => {
                    assert!(matches!(error, StorageMetadataError::Unauthenticated(_)))
                }
                _ => assert!(
                    matches!(error, StorageMetadataError::Failed(_)),
                    "late {code:?} must not become absence"
                ),
            }
            assert_eq!(mock_storage().query_requests_for(&address).len(), 1);
        }
    }

    #[tokio::test]
    async fn streamed_enumeration_preserves_initial_absence_and_auth_errors() {
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        for code in [
            Code::NotFound,
            Code::PermissionDenied,
            Code::Unauthenticated,
        ] {
            let address = unique_test_address("streamed-initial-error");
            mock_storage().fail(MetadataOp::Query, &address, None, code);
            let error = get_all_storage_metadata_values(&address, "test-token")
                .await
                .unwrap_err();
            match code {
                Code::PermissionDenied => {
                    assert!(matches!(error, StorageMetadataError::PermissionDenied(_)))
                }
                Code::Unauthenticated => {
                    assert!(matches!(error, StorageMetadataError::Unauthenticated(_)))
                }
                _ => assert!(matches!(error, StorageMetadataError::NotFound)),
            }
            assert_eq!(mock_storage().query_requests_for(&address).len(), 1);
        }
    }

    #[tokio::test]
    async fn streamed_enumeration_rejects_not_found_after_an_empty_page() {
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        let address = unique_test_address("streamed-empty-page-error");
        mock_storage().queue_metadata_query_stream(
            &address,
            vec![
                Ok(metadata_proto::QueryMetadataResponse { results: vec![] }),
                Err(Code::NotFound),
            ],
        );
        let error = get_all_storage_metadata_values(&address, "test-token")
            .await
            .unwrap_err();
        assert!(matches!(error, StorageMetadataError::Failed(_)));
    }

    #[tokio::test]
    async fn streamed_enumeration_preserves_resource_kind_and_default_namespace() {
        use metadata_proto::resource_location::Resource;
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        let base = unique_test_address("streamed-locations");
        for (address, expected_kind) in [
            (format!("{base}/file [raw].png"), "address"),
            (format!("{base}/folder/"), "folder"),
            (format!("{base}/folder%2F"), "folder"),
            (format!("{base}/folder%2f"), "folder"),
            (format!("{base}/file?version-id=1&etag=abc"), "identity"),
            (format!("{base}/folder/?etag=abc"), "identity"),
            (format!("{base}/file?%65tag=abc"), "address"),
            (format!("{base}/file?other=etag=abc"), "address"),
            (format!("{base}/file?ETag=abc"), "address"),
            (format!("{base}/file#fragment?etag=abc"), "address"),
            ("file-storage://stream-root".to_string(), "folder"),
            ("file-storage://stream-root?etag=abc".to_string(), "folder"),
            ("https://stream-root.invalid".to_string(), "folder"),
            ("urn:streamed:opaque-resource".to_string(), "address"),
            ("urn:opaque-é".to_string(), "address"),
        ] {
            let canonical = canonicalize_resource_address(&address);
            get_all_storage_metadata_values(&address, "test-token")
                .await
                .unwrap();
            let requests = mock_storage().query_requests_for(&canonical);
            let request = requests.last().unwrap();
            assert_eq!(request.namespace, None);
            let (actual_kind, selected) = match request
                .resource_location
                .as_ref()
                .unwrap()
                .resource
                .as_ref()
                .unwrap()
            {
                Resource::ResourceAddress(address) => ("address", address.as_str()),
                Resource::ResourceIdentity(identity) => {
                    ("identity", identity.encoded_identity.as_str())
                }
                Resource::FolderAddress(folder) => ("folder", folder.uri.as_str()),
            };
            assert_eq!(actual_kind, expected_kind, "{address}");
            assert_eq!(selected, canonical);
        }
    }

    #[tokio::test]
    async fn streamed_enumeration_rejects_invalid_uris_before_querying_storage() {
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        for address in [
            "not a uri",
            "relative/path",
            "https://example.invalid/%",
            "https://example.invalid/%XZ",
            "urn:opaque invalid",
            "urn:opaque\"quote",
            "https://example.invalid/object#first#second",
        ] {
            let error = get_all_storage_metadata_values(address, "test-token")
                .await
                .expect_err(address);
            assert!(
                matches!(error, StorageMetadataError::Failed(_)),
                "{address}"
            );
            assert!(mock_storage()
                .query_requests_for(&canonicalize_resource_address(address))
                .is_empty());
        }
    }

    #[tokio::test]
    async fn rollback_snapshot_keeps_single_key_unary_read() {
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");
        let address = unique_test_address("unary-snapshot");
        mock_storage().seed(
            &address,
            "snapshot",
            serde_json::json!({"identity": "before"}),
        );
        assert_eq!(
            get_storage_metadata_value(&address, "snapshot", "test-token")
                .await
                .unwrap(),
            Some(serde_json::json!({"identity": "before"}))
        );
        let calls = mock_storage().calls_for(&address);
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].op, MetadataOp::Get);
        assert_eq!(calls[0].key.as_deref(), Some("snapshot"));
        assert!(mock_storage().query_requests_for(&address).is_empty());
    }

    #[tokio::test]
    async fn storage_calls_canonicalize_raw_resource_addresses() {
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");

        let base = unique_test_address("raw-resource-address");
        let raw_address = format!("{base}/9728-pekanno\u{0308}t [w1200 x h400]mm bump_noise.png");
        let canonical_address = crate::resource::canonicalize_resource_address(&raw_address);
        let value = serde_json::json!({ "status": "SUCCESS" });

        update_storage_metadata(&raw_address, "single-delete", &value, "test-token")
            .await
            .expect("update should use the canonical resource address");
        update_storage_metadata(&raw_address, "batch-delete", &value, "test-token")
            .await
            .expect("second update should use the canonical resource address");

        let metadata = get_all_storage_metadata(&raw_address, "test-token")
            .await
            .expect("enumeration should use the canonical resource address");
        assert_eq!(metadata.len(), 2);
        assert!(mock_storage().calls_for(&raw_address).is_empty());
        assert!(mock_storage().has_key(&canonical_address, "single-delete"));

        remove_storage_metadata(&raw_address, "single-delete", "test-token")
            .await
            .expect("single delete should use the canonical resource address");
        let batch = remove_storage_metadata_batch(&[(&raw_address, "batch-delete")], "test-token")
            .await
            .expect("batch delete should use the canonical resource address");
        assert!(matches!(
            batch.entries.as_slice(),
            [StorageMetadataBatchEntryOutcome::Succeeded]
        ));
        assert!(mock_storage().metadata(&canonical_address).is_empty());
    }

    #[tokio::test]
    async fn batch_delete_preserves_failures_when_the_stream_ends_with_an_error() {
        crate::test_fixtures::init_test_runtime_config("thumbnail-common-metadata-tests");

        let address = unique_test_address("batch-stream-error.usd");
        mock_storage().fail(
            MetadataOp::Delete,
            &address,
            Some("failed-key"),
            Code::Internal,
        );
        mock_storage().fail_delete_batch_stream(&address, Code::Unavailable);

        let outcome = remove_storage_metadata_batch(&[(&address, "failed-key")], "test-token")
            .await
            .expect("the established stream should return its partial outcome");

        assert!(matches!(
            &outcome.entries[0],
            StorageMetadataBatchEntryOutcome::Failed(StorageMetadataError::Failed(message))
                if message == "mock storage: injected fault"
        ));
        assert!(matches!(
            outcome.terminal_error,
            Some(StorageMetadataError::Failed(message))
                if message.contains("injected delete-batch stream fault")
        ));
    }
}

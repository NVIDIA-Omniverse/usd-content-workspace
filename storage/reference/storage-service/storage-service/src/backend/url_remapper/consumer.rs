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

use tonic::async_trait;
use tracing::debug;

use crate::{
    backend::{metadata::Metadata, url_remapper::service::UrlRemapperService},
    common::url_remapper::RewriteMode,
    pubsub::types::{
        ConsumeRequest, ConsumeResults, Consumer, DirEventData, ObjectCreatedEventData, ObjectDeletedEventData,
        StorageEvent,
    },
};

impl<T: Metadata, S> UrlRemapperService<T, S> {
    /// Return a copy of the event for every alias of its resource address.
    fn rewrite_event(&self, event: &StorageEvent) -> Vec<StorageEvent> {
        match event {
            StorageEvent::ObjectCreated(data) => self
                .mapper
                .rev_rewrite_unversioned_url_with_all_rules(&data.resource_address)
                .map(|(resource_address, rule_tag)| {
                    let resource_identity = self
                        .mapper
                        .rev_rewrite_unversioned_url_with_tag(rule_tag, &data.resource_identity, RewriteMode::Precise)
                        .unwrap_or_else(|| data.resource_identity.clone());

                    StorageEvent::ObjectCreated(ObjectCreatedEventData {
                        source: data.source,
                        resource_address,
                        resource_identity,
                        sequencer: data.sequencer.clone(),
                        time: data.time,
                    })
                })
                .collect(),
            StorageEvent::ObjectDeleted(data) => self
                .mapper
                .rev_rewrite_unversioned_url_with_all_rules(&data.resource_address)
                .map(|(resource_address, _)| {
                    StorageEvent::ObjectDeleted(ObjectDeletedEventData {
                        source: data.source,
                        resource_address,
                        sequencer: data.sequencer.clone(),
                        time: data.time,
                    })
                })
                .collect(),
            StorageEvent::DirCreated(data) => self.rewrite_dir_event_data(data, StorageEvent::DirCreated),
            StorageEvent::DirDeleted(data) => self.rewrite_dir_event_data(data, StorageEvent::DirDeleted),
        }
    }

    fn rewrite_dir_event_data(&self, data: &DirEventData, wrap: fn(DirEventData) -> StorageEvent) -> Vec<StorageEvent> {
        self.mapper
            .rev_rewrite_unversioned_url_with_all_rules(&data.resource_address)
            .map(|(resource_address, _)| {
                wrap(DirEventData {
                    resource_address,
                    time: data.time,
                })
            })
            .collect()
    }
}

#[async_trait]
impl<T: Metadata, S: Consumer> Consumer for UrlRemapperService<T, S> {
    async fn consume(&self, mut events: ConsumeRequest) -> ConsumeResults {
        let request_count = events.len();
        // The request index of every appended alias event, in the order of appending.
        let mut alias_request_indices = Vec::new();
        for request_index in 0..request_count {
            let aliases = self.rewrite_event(&events[request_index]);
            if aliases.is_empty() {
                continue;
            }

            debug!(original = ?events[request_index], ?aliases, "storage event remapped");
            alias_request_indices.extend(std::iter::repeat_n(request_index, aliases.len()));
            events.extend(aliases);
        }

        if alias_request_indices.is_empty() {
            return self.inner.consume(events).await;
        }

        let event_count = events.len();
        let mut results = self.inner.consume(events).await;
        debug_assert_eq!(event_count, results.len());

        let alias_results = results.split_off(request_count);
        for (request_index, alias_result) in alias_request_indices.into_iter().zip(alias_results) {
            if results[request_index].is_ok() && alias_result.is_err() {
                results[request_index] = alias_result;
            }
        }

        results
    }
}

#[cfg(test)]
mod tests {
    use std::sync::{Arc, Mutex};

    use time::OffsetDateTime;

    use super::*;
    use crate::{
        common::url_remapper::test_helpers::{make_remapper, UnreachableMetadata},
        pubsub::types::{ConsumeResult, StorageEventSource},
    };

    const OVERLAPPING_RULES: &[(&str, &str)] = &[
        (
            "omniverse://content.example.com/a/",
            "https://backend.example.com/bucket/",
        ),
        (
            "omniverse://content.example.com/b/",
            "https://backend.example.com/bucket/nested/",
        ),
        (
            "omniverse://content.example.com/c/",
            "https://backend.example.com/bucket/",
        ),
        (
            "omniverse://content.example.com/a/nested/",
            "https://other.example.com/bucket/",
        ),
    ];

    #[derive(Debug, thiserror::Error)]
    #[error("{0}")]
    struct StubConsumerError(&'static str);

    struct StubConsumer {
        calls: Arc<Mutex<Vec<ConsumeRequest>>>,
        results: ConsumeResults,
    }

    #[async_trait]
    impl Consumer for StubConsumer {
        async fn consume(&self, events: ConsumeRequest) -> ConsumeResults {
            self.calls.lock().unwrap().push(events);
            self.results.clone()
        }
    }

    fn object_deleted(resource_address: &str) -> StorageEvent {
        StorageEvent::ObjectDeleted(ObjectDeletedEventData {
            source: StorageEventSource::S3,
            resource_address: resource_address.into(),
            sequencer: String::new(),
            time: OffsetDateTime::UNIX_EPOCH,
        })
    }

    fn object_created(resource_address: &str, resource_identity: &str) -> StorageEvent {
        StorageEvent::ObjectCreated(ObjectCreatedEventData {
            source: StorageEventSource::S3,
            resource_address: resource_address.into(),
            resource_identity: resource_identity.into(),
            sequencer: "sequencer".into(),
            time: OffsetDateTime::UNIX_EPOCH,
        })
    }

    fn dir_deleted(resource_address: &str) -> StorageEvent {
        StorageEvent::DirDeleted(DirEventData {
            resource_address: resource_address.into(),
            time: OffsetDateTime::UNIX_EPOCH,
        })
    }

    /// Sort events by resource address, because rules with source prefixes of equal length yield aliases in a
    /// per-process order.
    fn sorted_by_address(events: &[StorageEvent]) -> Vec<StorageEvent> {
        let mut events = events.to_vec();
        events.sort_unstable_by_key(|event| match event {
            StorageEvent::ObjectCreated(data) => data.resource_address.clone(),
            StorageEvent::ObjectDeleted(data) => data.resource_address.clone(),
            StorageEvent::DirCreated(data) | StorageEvent::DirDeleted(data) => data.resource_address.clone(),
        });

        events
    }

    fn failure(message: &'static str) -> ConsumeResult {
        Err(Arc::new(StubConsumerError(message)))
    }

    fn consumer(
        results: ConsumeResults,
    ) -> (
        UrlRemapperService<UnreachableMetadata, StubConsumer>,
        Arc<Mutex<Vec<ConsumeRequest>>>,
    ) {
        consumer_with_rules(
            &[("omniverse://host/mapped/", "https://backend.example/bucket/")],
            results,
        )
    }

    fn consumer_with_rules(
        rules: &[(&str, &str)],
        results: ConsumeResults,
    ) -> (
        UrlRemapperService<UnreachableMetadata, StubConsumer>,
        Arc<Mutex<Vec<ConsumeRequest>>>,
    ) {
        let calls = Arc::new(Mutex::new(Vec::new()));
        (
            UrlRemapperService {
                mapper: make_remapper(rules, false),
                address_filter: None,
                inner: StubConsumer {
                    calls: calls.clone(),
                    results,
                },
            },
            calls,
        )
    }

    async fn consume_partially_remapped(original_result: ConsumeResult, mapped_result: ConsumeResult) -> ConsumeResult {
        let original = object_deleted("https://backend.example/bucket/file.usd");
        let unmapped = object_deleted("https://other.example/file.usd");
        let mapped = object_deleted("omniverse://host/mapped/file.usd");
        let (consumer, calls) = consumer(vec![original_result, Ok(()), mapped_result]);

        let results = consumer.consume(vec![original.clone(), unmapped.clone()]).await;

        assert_eq!(*calls.lock().unwrap(), vec![vec![original, unmapped, mapped]]);
        assert_eq!(results.len(), 2);
        assert!(results[1].is_ok());

        results
            .into_iter()
            .next()
            .expect("response must contain the original event result")
    }

    #[tokio::test]
    async fn test_empty_batch_returns_empty_response() {
        let (consumer, calls) = consumer(Vec::new());

        let results = consumer.consume(Vec::new()).await;

        assert!(results.is_empty());
        assert_eq!(*calls.lock().unwrap(), vec![Vec::new()]);
    }

    #[tokio::test]
    async fn test_unmapped_batch_returns_underlying_response() {
        let event = object_deleted("https://other.example/file.usd");
        let (consumer, calls) = consumer(vec![failure("underlying failure")]);

        let results = consumer.consume(vec![event.clone()]).await;

        assert_eq!(results.len(), 1);
        assert_eq!(results[0].as_ref().unwrap_err().to_string(), "underlying failure");
        assert_eq!(*calls.lock().unwrap(), vec![vec![event]]);
    }

    #[tokio::test]
    async fn test_original_and_remapped_success_is_success() {
        assert!(consume_partially_remapped(Ok(()), Ok(())).await.is_ok());
    }

    #[tokio::test]
    async fn test_original_success_and_remapped_failure_is_failure() {
        let result = consume_partially_remapped(Ok(()), failure("remapped failure")).await;

        assert_eq!(result.unwrap_err().to_string(), "remapped failure");
    }

    #[tokio::test]
    async fn test_original_failure_and_remapped_success_is_failure() {
        let result = consume_partially_remapped(failure("original failure"), Ok(())).await;

        assert_eq!(result.unwrap_err().to_string(), "original failure");
    }

    #[tokio::test]
    async fn test_original_and_remapped_failure_returns_original_failure() {
        let result = consume_partially_remapped(failure("original failure"), failure("remapped failure")).await;

        assert_eq!(result.unwrap_err().to_string(), "original failure");
    }

    #[tokio::test]
    async fn test_object_deleted_is_published_under_every_resolving_alias() {
        let event = object_deleted("https://backend.example.com/bucket/nested/file.usd");
        let expected_aliases = vec![
            object_deleted("omniverse://content.example.com/b/file.usd"),
            object_deleted("omniverse://content.example.com/c/nested/file.usd"),
        ];
        let (consumer, calls) = consumer_with_rules(OVERLAPPING_RULES, vec![Ok(()); 3]);

        let results = consumer.consume(vec![event.clone()]).await;

        assert_eq!(results.len(), 1);
        assert!(results[0].is_ok());
        let calls = calls.lock().unwrap();
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0][0], event);
        assert_eq!(sorted_by_address(&calls[0][1..]), expected_aliases);
    }

    #[tokio::test]
    async fn test_object_created_identity_is_rewritten_for_every_alias() {
        let event = object_created(
            "https://backend.example.com/bucket/file.usd",
            "https://backend.example.com/bucket/file.usd?etag=1",
        );
        let expected_aliases = vec![
            object_created(
                "omniverse://content.example.com/a/file.usd",
                "omniverse://content.example.com/a/file.usd?etag=1",
            ),
            object_created(
                "omniverse://content.example.com/c/file.usd",
                "omniverse://content.example.com/c/file.usd?etag=1",
            ),
        ];
        let (consumer, calls) = consumer_with_rules(OVERLAPPING_RULES, vec![Ok(()); 3]);

        let results = consumer.consume(vec![event.clone()]).await;

        assert_eq!(results.len(), 1);
        assert!(results[0].is_ok());
        let calls = calls.lock().unwrap();
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0][0], event);
        assert_eq!(sorted_by_address(&calls[0][1..]), expected_aliases);
    }

    #[tokio::test]
    async fn test_dir_event_is_published_under_every_resolving_alias() {
        let event = dir_deleted("https://other.example.com/bucket/folder/");
        let (consumer, calls) = consumer_with_rules(OVERLAPPING_RULES, vec![Ok(()); 2]);

        let results = consumer.consume(vec![event.clone()]).await;

        assert_eq!(results.len(), 1);
        assert!(results[0].is_ok());
        assert_eq!(
            *calls.lock().unwrap(),
            vec![vec![
                event,
                dir_deleted("omniverse://content.example.com/a/nested/folder/"),
            ]]
        );
    }

    #[tokio::test]
    async fn test_alias_failure_is_returned_for_original_event() {
        let event = object_deleted("https://backend.example.com/bucket/nested/file.usd");
        let (consumer, calls) =
            consumer_with_rules(OVERLAPPING_RULES, vec![Ok(()), Ok(()), failure("second alias failure")]);

        let results = consumer.consume(vec![event]).await;

        assert_eq!(calls.lock().unwrap()[0].len(), 3);
        assert_eq!(results.len(), 1);
        assert_eq!(results[0].as_ref().unwrap_err().to_string(), "second alias failure");
    }
}

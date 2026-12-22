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

//! Reads and writes of the attribution entries, independent of the API version.

use std::time::{SystemTime, UNIX_EPOCH};

use futures::join;
use storage_core::traits::Request;
use storage_service_protos::google::protobuf::{value::Kind, Value};
use tracing::warn;

use crate::backend::metadata::{
    any::AnyMetadata, batch_error_entry::Code, delete_metadata_batch_response_entry::Outcome as DeleteOutcome,
    get_metadata_batch_response_entry::Outcome as GetOutcome,
    update_metadata_batch_response_entry::Outcome as UpdateOutcome, DeleteMetadataBatchRequest,
    DeleteMetadataBatchRequestEntry, GetMetadataBatchRequest, GetMetadataBatchRequestEntry, Metadata, ResourceLocation,
    UpdateMetadataBatchRequest, UpdateMetadataBatchRequestEntry,
};
use crate::backend::resource_attribution::SYSTEM_NAMESPACE;
use crate::common::error::PrettyPrintErrorExt;

/// The extended-metadata key the client-library reads as an object's creation time (seconds).
pub const CREATED_TIMESTAMP_KEY: &str = "created_timestamp";
pub const CREATED_BY_KEY: &str = "created_by";
pub const MODIFIED_BY_KEY: &str = "modified_by";
pub const MODIFIED_TIMESTAMP_KEY: &str = "modified_timestamp";

/// Who made a change, as far as the layer can tell.
#[derive(Clone, Debug)]
pub enum Attribution {
    /// The request carries no usable user id.
    Unknown,
    User(String),
}

/// The metadata resource location of a just-written file/object at `uri`.
pub fn resource_address_location(uri: String) -> ResourceLocation {
    ResourceLocation::ResourceAddress(uri, None)
}

/// The metadata resource location of a just-created folder at `uri`.
pub fn folder_address_location(uri: String) -> ResourceLocation {
    ResourceLocation::FolderAddress(uri, None)
}

/// Record the attribution of a just-created or just-overwritten resource. `created_timestamp` and
/// `created_by` are written only when `created_timestamp` is definitively absent.
///
/// The read-then-write is not atomic, and the entries are written after the storage call returns,
/// so concurrent writers of the same resource may leave the attribution of either one. This is
/// immaterial for display-only attribution.
// TODO: write `created_timestamp` and `created_by` with a conditional (create-only) write instead of
// the read-then-write once the metadata backend contract supports conditional writes.
pub async fn record_attribution(metadata: &AnyMetadata, location: ResourceLocation, attribution: Attribution) {
    let created = is_created_timestamp_absent(metadata, &location).await;
    let seconds = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_secs_f64())
        .unwrap_or_default();

    let mut updates = Vec::with_capacity(4);
    if created {
        updates.push(update_entry(
            &location,
            CREATED_TIMESTAMP_KEY,
            None,
            Kind::NumberValue(seconds),
        ));
        if let Attribution::User(user_id) = &attribution {
            updates.push(update_entry(
                &location,
                CREATED_BY_KEY,
                Some(SYSTEM_NAMESPACE),
                Kind::StringValue(user_id.clone()),
            ));
        }
    }
    updates.push(update_entry(
        &location,
        MODIFIED_TIMESTAMP_KEY,
        Some(SYSTEM_NAMESPACE),
        Kind::NumberValue(seconds),
    ));

    match attribution {
        Attribution::Unknown => {
            join!(
                update_entries(metadata, &location, updates),
                delete_entries(metadata, &location, &[(MODIFIED_BY_KEY, Some(SYSTEM_NAMESPACE))]),
            );
        },
        Attribution::User(user_id) => {
            updates.push(update_entry(
                &location,
                MODIFIED_BY_KEY,
                Some(SYSTEM_NAMESPACE),
                Kind::StringValue(user_id),
            ));
            update_entries(metadata, &location, updates).await;
        },
    }
}

/// Record the attribution of a moved resource at its destination and remove it from the source,
/// which no longer holds the resource; otherwise the next resource written there would inherit the
/// moved resource's creator.
pub async fn record_move(
    metadata: &AnyMetadata,
    source: ResourceLocation,
    destination: ResourceLocation,
    attribution: Attribution,
) {
    // A move onto the same address must keep the attribution just recorded, so it skips the removal.
    if source == destination {
        record_attribution(metadata, destination, attribution).await;

        return;
    }

    join!(
        delete_attribution(metadata, source),
        record_attribution(metadata, destination, attribution),
    );
}

async fn update_entries(
    metadata: &AnyMetadata,
    location: &ResourceLocation,
    updates: Vec<UpdateMetadataBatchRequestEntry>,
) {
    match metadata
        .update_metadata_batch(Request::new(UpdateMetadataBatchRequest { requests: updates }))
        .await
    {
        Ok(response) => {
            for entry in response.results {
                if let Some(UpdateOutcome::Error(error)) = entry.outcome {
                    warn!(?location, ?error, "resource attribution: metadata write failed");
                }
            }
        },
        Err(error) => {
            warn!(?location, error = %error.pretty(), "resource attribution: metadata write call failed");
        },
    }
}

/// Whether `created_timestamp` is definitively absent. On any ambiguity (read failure, unexpected
/// error) report it as present, so an overwrite never resets the creation time or the creator.
async fn is_created_timestamp_absent(metadata: &AnyMetadata, location: &ResourceLocation) -> bool {
    let request = Request::new(GetMetadataBatchRequest {
        requests: vec![GetMetadataBatchRequestEntry {
            resource_location: location.clone(),
            user_metadata_key: CREATED_TIMESTAMP_KEY.to_owned(),
            namespace: None,
        }],
    });
    match metadata.get_metadata_batch(request).await {
        Ok(response) => match response.results.into_iter().next().and_then(|entry| entry.outcome) {
            Some(GetOutcome::Success(_)) => false,
            Some(GetOutcome::Error(error)) if error.code == Code::NotFound as i32 => true,
            other => {
                warn!(
                    ?location,
                    ?other,
                    "resource attribution: could not confirm creation, leaving it unset"
                );

                false
            },
        },
        Err(error) => {
            warn!(?location, error = %error.pretty(), "resource attribution: metadata read failed, leaving creation unset");

            false
        },
    }
}

/// Best-effort removal of the attribution entries at an address that no longer holds the resource.
/// Call it only after the underlying delete or move has succeeded.
pub async fn delete_attribution(metadata: &AnyMetadata, location: ResourceLocation) {
    delete_entries(
        metadata,
        &location,
        &[
            (CREATED_TIMESTAMP_KEY, None),
            (CREATED_BY_KEY, Some(SYSTEM_NAMESPACE)),
            (MODIFIED_BY_KEY, Some(SYSTEM_NAMESPACE)),
            (MODIFIED_TIMESTAMP_KEY, Some(SYSTEM_NAMESPACE)),
        ],
    )
    .await;
}

/// Best-effort removal of metadata entries. `NotFound` outcomes are expected, as the resource may
/// predate this layer or have been written without a known user.
async fn delete_entries(metadata: &AnyMetadata, location: &ResourceLocation, entries: &[(&str, Option<&str>)]) {
    let requests = entries
        .iter()
        .map(|(key, namespace)| DeleteMetadataBatchRequestEntry {
            resource_location: location.clone(),
            user_metadata_key: (*key).to_owned(),
            expected_etag: None,
            namespace: namespace.map(str::to_owned),
        })
        .collect();
    match metadata
        .delete_metadata_batch(Request::new(DeleteMetadataBatchRequest { requests }))
        .await
    {
        Ok(response) => {
            for entry in response.results {
                if let Some(DeleteOutcome::Error(error)) = entry.outcome {
                    if error.code != Code::NotFound as i32 {
                        warn!(?location, ?error, "resource attribution: metadata delete failed");
                    }
                }
            }
        },
        Err(error) => {
            warn!(?location, error = %error.pretty(), "resource attribution: metadata delete call failed");
        },
    }
}

fn update_entry(
    location: &ResourceLocation,
    key: &str,
    namespace: Option<&str>,
    value: Kind,
) -> UpdateMetadataBatchRequestEntry {
    UpdateMetadataBatchRequestEntry {
        resource_location: location.clone(),
        user_metadata_key: key.to_owned(),
        user_metadata: Value { kind: Some(value) },
        expected_etag: None,
        namespace: namespace.map(str::to_owned),
    }
}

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

use storage_core::traits::{generate_storage_trait, BoxStream, Request, Result, StreamingOptions};
use storage_service_protos::google::protobuf::Value;
pub use storage_service_protos::nvidia::omniverse::storage::metadata::v1alpha::{
    batch_error_entry, delete_metadata_batch_response_entry, get_metadata_batch_response_entry,
    update_metadata_batch_response_entry, BatchErrorEntry, DeleteMetadataBatchResponse,
    DeleteMetadataBatchResponseEntry, DeleteMetadataBatchResponseEntrySuccess, GetMetadataBatchResponse,
    GetMetadataBatchResponseEntry, QueryMetadataResponse, QueryMetadataResponseEntry, UpdateMetadataBatchResponse,
    UpdateMetadataBatchResponseEntry, UpdateMetadataBatchResponseEntrySuccess, UserMetadataValue,
};

use crate::common::strong_etag::StrongEtag;

pub mod any;
pub mod batch;
pub mod cache;
pub mod canonicalization;
pub mod egress_throttle;
pub mod error;
pub mod location;
pub mod metrics;
pub mod postgres;
pub mod reject_duplicates;
pub mod router;
pub mod types;
pub mod utils;

#[cfg(feature = "dynamodb")]
pub mod dynamodb;

#[cfg(feature = "cosmosdb")]
pub mod azure_cosmosdb;

pub const DEFAULT_NAMESPACE_NAME: &str = "default";

pub struct QueryMetadataResponsePage {
    pub response: QueryMetadataResponse,
    pub next_continuation_handle: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct GetMetadataBatchRequest {
    pub requests: Vec<GetMetadataBatchRequestEntry>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct GetMetadataBatchRequestEntry {
    pub resource_location: ResourceLocation,
    pub user_metadata_key: String,
    pub namespace: Option<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct QueryMetadataRequest {
    pub resource_location: ResourceLocation,
    pub namespace: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct UpdateMetadataBatchRequest {
    pub requests: Vec<UpdateMetadataBatchRequestEntry>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct UpdateMetadataBatchRequestEntry {
    pub resource_location: ResourceLocation,
    pub user_metadata_key: String,
    pub user_metadata: Value,
    pub expected_etag: Option<String>,
    pub namespace: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct DeleteMetadataBatchRequest {
    pub requests: Vec<DeleteMetadataBatchRequestEntry>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct DeleteMetadataBatchRequestEntry {
    pub resource_location: ResourceLocation,
    pub user_metadata_key: String,
    pub expected_etag: Option<String>,
    pub namespace: Option<String>,
}

/// A resource location.
///
/// `UriCanonicalization` canonicalizes every location, fills in its [`LegacyResourceUriHint`] and rewrites every resource identity
/// into the content at its resource address, so the layers below it never receive a resource identity.
#[derive(Debug, Clone, PartialEq)]
pub enum ResourceLocation {
    ResourceAddress(String, Option<LegacyResourceUriHint>),
    ResourceIdentity(String),
    FolderAddress(String, Option<LegacyResourceUriHint>),
    ContentAtResourceAddress(ContentAtResourceAddress, Option<LegacyResourceUriHint>),
}

impl ResourceLocation {
    /// Returns the key of the location in `metadata_v2`, see [`location::ResourceLocationRef::encode`].
    ///
    /// # Panics
    ///
    /// Panics on a resource identity, which `UriCanonicalization` rewrites into the content at its resource address.
    pub fn encode(&self) -> Vec<u8> {
        location::ResourceLocationRef::new(self).encode()
    }

    pub fn legacy_resource_uri_hint(&self) -> Option<&LegacyResourceUriHint> {
        match self {
            Self::ResourceAddress(_, hint) | Self::FolderAddress(_, hint) | Self::ContentAtResourceAddress(_, hint) => {
                hint.as_ref()
            },
            Self::ResourceIdentity(_) => None,
        }
    }
}

/// A resource address with the etag of the content it names.
#[derive(Debug, Clone, PartialEq)]
pub struct ContentAtResourceAddress {
    pub resource_address: String,
    pub resource_etag: ResourceEtag,
}

/// The etag of the content at a resource address.
#[derive(Debug, Clone, PartialEq)]
pub enum ResourceEtag {
    /// A strong entity tag, which every v1beta2 request carries.
    Strong(StrongEtag),
    /// The etag of a v1alpha or v1beta resource identity that is not a strong entity tag, which those API versions
    /// accept as release 1.2.5 does.
    Legacy(String),
}

impl ResourceEtag {
    pub fn as_str(&self) -> &str {
        match self {
            Self::Strong(etag) => etag.as_str(),
            Self::Legacy(etag) => etag,
        }
    }
}

impl From<String> for ResourceEtag {
    /// Keeps a strong entity tag as such, so that one etag always takes the same variant.
    fn from(etag: String) -> Self {
        match StrongEtag::try_from(etag.clone()) {
            Ok(etag) => Self::Strong(etag),
            Err(_) => Self::Legacy(etag),
        }
    }
}

/// The resource URI that release 1.2.5 keys the metadata of a resource location by in the `metadata` table. A
/// resource address with a version ID or an etag has none.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct LegacyResourceUriHint(pub String);

impl LegacyResourceUriHint {
    pub fn as_str(&self) -> &str {
        &self.0
    }
}

generate_storage_trait! {
    Metadata {
        async fn get_metadata_batch(&self, request: Request<GetMetadataBatchRequest>) -> Result<GetMetadataBatchResponse>;
        async fn query_metadata(&self, request: Request<QueryMetadataRequest>, options: StreamingOptions) -> Result<BoxStream<QueryMetadataResponsePage>>;
        async fn update_metadata_batch(&self, request: Request<UpdateMetadataBatchRequest>) -> Result<UpdateMetadataBatchResponse>;
        async fn delete_metadata_batch(&self, request: Request<DeleteMetadataBatchRequest>) -> Result<DeleteMetadataBatchResponse>;
    }
}

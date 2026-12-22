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

use storage_core::traits::Result;
use storage_service_protos::nvidia::omniverse::metadata::v1beta as mp;
use storage_service_protos::nvidia::omniverse::storage::metadata::v1alpha as ssp;

use crate::{
    api::metadata_api::adapters::{request_error, RequestError},
    backend::metadata as md,
};

pub fn get_metadata_batch_request(request: mp::GetMetadataBatchRequest) -> Result<md::GetMetadataBatchRequest> {
    Ok(md::GetMetadataBatchRequest {
        requests: request
            .requests
            .into_iter()
            .map(|entry| {
                Ok(md::GetMetadataBatchRequestEntry {
                    resource_location: resource_location_to_md(entry.resource_location)?,
                    user_metadata_key: entry.user_metadata_key,
                    namespace: entry.namespace,
                })
            })
            .collect::<Result<_, RequestError>>()?,
    })
}

pub fn query_metadata_request(request: mp::QueryMetadataRequest) -> Result<md::QueryMetadataRequest> {
    Ok(md::QueryMetadataRequest {
        resource_location: resource_location_to_md(request.resource_location)?,
        namespace: request.namespace,
    })
}

pub fn update_metadata_batch_request(
    request: mp::UpdateMetadataBatchRequest,
) -> Result<md::UpdateMetadataBatchRequest> {
    Ok(md::UpdateMetadataBatchRequest {
        requests: request
            .requests
            .into_iter()
            .map(|entry| {
                Ok(md::UpdateMetadataBatchRequestEntry {
                    resource_location: resource_location_to_md(entry.resource_location)?,
                    user_metadata_key: entry.user_metadata_key,
                    user_metadata: entry
                        .user_metadata
                        .ok_or_else(|| request_error::UserMetadataValueMissing.build())?,
                    expected_etag: entry.expected_etag,
                    namespace: entry.namespace,
                })
            })
            .collect::<Result<_, RequestError>>()?,
    })
}

pub fn delete_metadata_batch_request(
    request: mp::DeleteMetadataBatchRequest,
) -> Result<md::DeleteMetadataBatchRequest> {
    Ok(md::DeleteMetadataBatchRequest {
        requests: request
            .requests
            .into_iter()
            .map(|entry| {
                Ok(md::DeleteMetadataBatchRequestEntry {
                    resource_location: resource_location_to_md(entry.resource_location)?,
                    user_metadata_key: entry.user_metadata_key,
                    expected_etag: entry.expected_etag,
                    namespace: entry.namespace,
                })
            })
            .collect::<Result<_, RequestError>>()?,
    })
}

pub fn get_metadata_batch_response(response: ssp::GetMetadataBatchResponse) -> mp::GetMetadataBatchResponse {
    use mp::get_metadata_batch_response_entry::Outcome as Out;
    use ssp::get_metadata_batch_response_entry::Outcome as In;

    mp::GetMetadataBatchResponse {
        results: response
            .results
            .into_iter()
            .map(|entry| mp::GetMetadataBatchResponseEntry {
                request_index: entry.request_index,
                outcome: entry.outcome.map(|outcome| match outcome {
                    In::Success(value) => Out::Success(user_metadata_value_to_mp(value)),
                    In::Error(error) => Out::Error(batch_error_to_mp(error)),
                }),
            })
            .collect(),
    }
}

pub fn query_metadata_response(response: ssp::QueryMetadataResponse) -> mp::QueryMetadataResponse {
    mp::QueryMetadataResponse {
        results: response
            .results
            .into_iter()
            .map(|entry| mp::QueryMetadataResponseEntry {
                user_metadata_key: entry.user_metadata_key,
                user_metadata: entry.user_metadata.map(user_metadata_value_to_mp),
            })
            .collect(),
    }
}

pub fn update_metadata_batch_response(response: ssp::UpdateMetadataBatchResponse) -> mp::UpdateMetadataBatchResponse {
    use mp::update_metadata_batch_response_entry::Outcome as Out;
    use ssp::update_metadata_batch_response_entry::Outcome as In;

    mp::UpdateMetadataBatchResponse {
        results: response
            .results
            .into_iter()
            .map(|entry| mp::UpdateMetadataBatchResponseEntry {
                request_index: entry.request_index,
                outcome: entry.outcome.map(|outcome| match outcome {
                    In::Success(success) => {
                        Out::Success(mp::UpdateMetadataBatchResponseEntrySuccess { etag: success.etag })
                    },
                    In::Error(error) => Out::Error(batch_error_to_mp(error)),
                }),
            })
            .collect(),
    }
}

pub fn delete_metadata_batch_response(response: ssp::DeleteMetadataBatchResponse) -> mp::DeleteMetadataBatchResponse {
    use mp::delete_metadata_batch_response_entry::Outcome as Out;
    use ssp::delete_metadata_batch_response_entry::Outcome as In;

    mp::DeleteMetadataBatchResponse {
        results: response
            .results
            .into_iter()
            .map(|entry| mp::DeleteMetadataBatchResponseEntry {
                request_index: entry.request_index,
                outcome: entry.outcome.map(|outcome| match outcome {
                    In::Success(_) => Out::Success(mp::DeleteMetadataBatchResponseEntrySuccess {}),
                    In::Error(error) => Out::Error(batch_error_to_mp(error)),
                }),
            })
            .collect(),
    }
}

fn resource_location_to_md(value: Option<mp::ResourceLocation>) -> Result<md::ResourceLocation, RequestError> {
    use mp::resource_location::Resource;

    match value.and_then(|value| value.resource) {
        Some(Resource::ResourceAddress(uri)) => Ok(md::ResourceLocation::ResourceAddress(uri, None)),
        Some(Resource::ResourceIdentity(identity)) => {
            Ok(md::ResourceLocation::ResourceIdentity(identity.encoded_identity))
        },
        Some(Resource::FolderAddress(folder)) => Ok(md::ResourceLocation::FolderAddress(folder.uri, None)),
        None => request_error::ResourceLocationMissing.fail(),
    }
}

fn user_metadata_value_to_mp(value: ssp::UserMetadataValue) -> mp::UserMetadataValue {
    mp::UserMetadataValue {
        value: value.value,
        etag: value.etag,
    }
}

fn batch_error_to_mp(value: ssp::BatchErrorEntry) -> mp::BatchErrorEntry {
    mp::BatchErrorEntry {
        code: value.code,
        message: value.message,
    }
}

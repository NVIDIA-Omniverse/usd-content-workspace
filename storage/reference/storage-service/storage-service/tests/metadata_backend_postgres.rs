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

//! The PostgreSQL metadata backend keeps metadata by resource location in `metadata_v2`, a value of its own for every
//! kind of resource location of a path. Its compatibility with release 1.2.5 is tested in
//! `metadata_backend_postgres_compatibility.rs`.

mod common;

use rstest::{fixture, rstest};
use storage_service_protos::google::protobuf::{value::Kind, Value};

use crate::common::clients::metadata::types::v1beta2::{
    get_metadata_batch_response_entry, update_metadata_batch_response_entry, GetMetadataBatchRequest,
    GetMetadataBatchRequestEntry, GetMetadataBatchResponseEntry, ResourceLocation, ResourceLocationExt as _,
    UpdateMetadataBatchRequest, UpdateMetadataBatchRequestEntry, UpdateMetadataBatchResponseEntry, UserMetadataValue,
};
use crate::common::random::get_random_alphanumeric_string;
use crate::common::service::Service;
use crate::common::types::Interface;

const SCHEMA: &str = "metadata_backend_postgres";
const ETAG: &str = "\"e1\"";

#[fixture]
#[once]
fn service() -> Service {
    common::env::get_env().unwrap_postgres().create_schema(SCHEMA);

    Service::builder()
        .enable_s3(true)
        .enable_postgres_metadata_in_schema(SCHEMA)
        .start()
}

/// Every kind of resource location of a path reads back what it wrote, although some of them share a row of release
/// 1.2.5: a versioned resource address keeps values of its own.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_every_location_kind_reads_back_its_own_value(
    service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    let client = service.metadata_v1beta2_client(interface).await;
    let address = random_address(service);
    let resource_address = ResourceLocation::resource_address(&address);
    let versioned_address = ResourceLocation::resource_address(format!("{address}?version-id=v1"));
    let content = ResourceLocation::content_at_resource_address(&address, ETAG);
    let versioned_content = ResourceLocation::content_at_resource_address(format!("{address}?version-id=v1"), ETAG);
    let address_with_slash = ResourceLocation::resource_address(format!("{address}/"));
    let folder = ResourceLocation::folder_address(&address);

    let updated = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry(resource_address.clone(), "address"),
                update_entry(versioned_address.clone(), "versioned-address"),
                update_entry(content.clone(), "content"),
                update_entry(versioned_content.clone(), "versioned-content"),
                update_entry(address_with_slash.clone(), "address-with-slash"),
                update_entry(folder.clone(), "folder"),
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_eq!(
        client
            .get_metadata_batch_sorted(GetMetadataBatchRequest {
                requests: vec![
                    get_entry(resource_address),
                    get_entry(versioned_address),
                    get_entry(content),
                    get_entry(versioned_content),
                    get_entry(address_with_slash),
                    get_entry(folder),
                ],
            })
            .await
            .expect("get metadata batch failed")
            .results,
        [
            get_success(0, "address", &updated.results[0]),
            get_success(1, "versioned-address", &updated.results[1]),
            get_success(2, "content", &updated.results[2]),
            get_success(3, "versioned-content", &updated.results[3]),
            get_success(4, "address-with-slash", &updated.results[4]),
            get_success(5, "folder", &updated.results[5]),
        ]
    );
}

fn random_address(service: &Service) -> String {
    service
        .s3_url_builder()
        .path(get_random_alphanumeric_string(16))
        .to_string()
}

fn string_value(value: impl Into<String>) -> Value {
    Value {
        kind: Some(Kind::StringValue(value.into())),
    }
}

/// An entry that writes `value` to the key `key` of `location`.
fn update_entry(location: ResourceLocation, value: &str) -> UpdateMetadataBatchRequestEntry {
    UpdateMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: "key".into(),
        user_metadata: Some(string_value(value)),
        expected_etag: None,
        namespace: None,
    }
}

/// An entry that reads the key `key` of `location`.
fn get_entry(location: ResourceLocation) -> GetMetadataBatchRequestEntry {
    GetMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: "key".into(),
        namespace: None,
    }
}

/// The entry that a read of `value` returns at `request_index`, with the etag that the write `written` returned.
fn get_success(
    request_index: u32,
    value: &str,
    written: &UpdateMetadataBatchResponseEntry,
) -> GetMetadataBatchResponseEntry {
    let Some(update_metadata_batch_response_entry::Outcome::Success(success)) = &written.outcome else {
        panic!("the write failed: {written:?}");
    };

    GetMetadataBatchResponseEntry {
        request_index,
        outcome: Some(get_metadata_batch_response_entry::Outcome::Success(UserMetadataValue {
            value: Some(string_value(value)),
            etag: success.etag.clone(),
        })),
    }
}

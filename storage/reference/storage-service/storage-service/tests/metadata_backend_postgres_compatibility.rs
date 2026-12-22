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

//! Compatibility of the PostgreSQL metadata backend with release 1.2.5, which reads and writes the `metadata` table by
//! resource URI while this release keeps metadata by resource location in `metadata_v2` and writes the `metadata` table
//! next to it. Plain SQL on connections that never mark their transactions stands in for release 1.2.5. This suite
//! goes once that compatibility is dropped.

mod common;

use std::time::Duration;

use assert_matches::assert_matches;
use rstest::{fixture, rstest};
use storage_service_protos::google::protobuf::{value::Kind, Value};

use crate::common::clients::metadata::types::v1beta2::{ResourceLocation, ResourceLocationExt as _};
use crate::common::clients::metadata::v1beta2::Client;
use crate::common::random::get_random_alphanumeric_string;
use crate::common::service::Service;
use crate::common::types::Interface;

/// The schema of [`service`].
const SCHEMA: &str = "metadata_backend_postgres_compatibility";
const ETAG: &str = "\"e1\"";
const ENCODED_ETAG: &str = "%22e1%22";
const STALE_ETAG: &str = "\"stale\"";
/// The cases of the 1.2.5 fixture that wrote a resource address with a version-id, which release 1.2.5 stored under the
/// plain address and this release keeps apart from it.
const RELEASE_1_2_5_VERSIONED_ADDRESSES: [&str; 1] = ["s06"];

#[fixture]
#[once]
fn service() -> Service {
    Schema::shared().start_service()
}

/// A listing of a versioned resource address never lists what the plain resource address wrote, and the other way
/// around. A resource address with an etag query is the plain resource address.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_versioned_address_and_plain_address_list_their_own_values(service: &Service) {
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let address = random_address(service);
    let plain = ResourceLocation::resource_address(&address);
    let versioned = ResourceLocation::resource_address(format!("{address}?version-id=v1"));
    let by_etag = ResourceLocation::resource_address(format!("{address}?etag={ENCODED_ETAG}"));

    write(&client, plain.clone(), "by-plain", "plain", None)
        .await
        .expect("write failed");
    write(&client, versioned.clone(), "by-versioned", "versioned", None)
        .await
        .expect("write failed");
    write(&client, by_etag.clone(), "by-etag", "by-etag", None)
        .await
        .expect("write failed");

    assert_eq!(
        list(&client, versioned).await,
        [("by-versioned".to_owned(), "versioned".to_owned())]
    );
    assert_eq!(
        list(&client, by_etag).await,
        [
            ("by-etag".to_owned(), "by-etag".to_owned()),
            ("by-plain".to_owned(), "plain".to_owned())
        ]
    );
    assert_eq!(
        list(&client, plain).await,
        [
            ("by-etag".to_owned(), "by-etag".to_owned()),
            ("by-plain".to_owned(), "plain".to_owned())
        ]
    );
}

/// A delete of the resource address with an etag query, `<O>?etag="E"`, leaves the value of the content at the resource
/// address `<O>` with the resource etag `"E"` and its row of release 1.2.5.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_of_the_etag_form_address_leaves_the_content_at_the_same_etag(
    service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    let client = service.metadata_v1beta2_client(interface).await;
    let schema = Schema::shared();
    let address = random_address(service);
    let content_uri = format!("{address}?etag={ENCODED_ETAG}");
    let etag_address = ResourceLocation::resource_address(&content_uri);
    let content = ResourceLocation::content_at_resource_address(&address, ETAG);
    write(&client, etag_address.clone(), "key", "by-address", None)
        .await
        .expect("write failed");
    let content_etag = write(&client, content.clone(), "key", "by-content", None)
        .await
        .expect("write failed");

    let deleted = delete(&client, etag_address.clone(), "key", None).await;

    assert_eq!(deleted, Ok(()));
    assert_eq!(read_value(&client, etag_address, "key").await, None);
    assert_eq!(
        read_value(&client, content, "key").await,
        Some(("by-content".to_owned(), content_etag))
    );
    assert_eq!(schema.resource_keys(&content_uri), ["key"]);
}

/// A delete of the content at the resource address `<O>` with the resource etag `"E"` leaves the value of the resource
/// address with an etag query, `<O>?etag="E"`.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_of_the_content_at_an_etag_leaves_the_etag_form_address(
    service: &Service,
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    let client = service.metadata_v1beta2_client(interface).await;
    let address = random_address(service);
    let etag_address = ResourceLocation::resource_address(format!("{address}?etag={ENCODED_ETAG}"));
    let content = ResourceLocation::content_at_resource_address(&address, ETAG);
    let address_etag = write(&client, etag_address.clone(), "key", "by-address", None)
        .await
        .expect("write failed");
    write(&client, content.clone(), "key", "by-content", None)
        .await
        .expect("write failed");

    let deleted = delete(&client, content.clone(), "key", None).await;

    assert_eq!(deleted, Ok(()));
    assert_eq!(read_value(&client, content, "key").await, None);
    assert_eq!(
        read_value(&client, etag_address, "key").await,
        Some(("by-address".to_owned(), address_etag))
    );
}

/// The v1beta resource identity of a content and the content at the resource address that it names with that etag,
/// the address with the etag or the versioned address, are the same locations.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_v1beta_identity_and_content_at_address_share_their_location(service: &Service) {
    use crate::common::clients::metadata::types::v1beta::{self, ResourceLocationExt as _};

    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let v1beta_client = service.metadata_v1beta_client(Interface::Grpc).await;
    let address = random_address(service);
    let identity = v1beta::ResourceLocation::resource_identity(format!("{address}?etag={ENCODED_ETAG}"));
    let versioned_identity =
        v1beta::ResourceLocation::resource_identity(format!("{address}?version-id=v1&etag={ENCODED_ETAG}"));

    let identity_etag = v1beta_client
        .set_metadata_value(identity, "key", string_value("by-identity"))
        .await
        .expect("write failed");
    let versioned_identity_etag = v1beta_client
        .set_metadata_value(versioned_identity, "key", string_value("by-versioned-identity"))
        .await
        .expect("write failed");

    assert_eq!(
        read_value(
            &client,
            ResourceLocation::content_at_resource_address(format!("{address}?etag={ENCODED_ETAG}"), ETAG),
            "key"
        )
        .await,
        Some(("by-identity".to_owned(), identity_etag))
    );
    assert_eq!(
        read_value(
            &client,
            ResourceLocation::content_at_resource_address(format!("{address}?version-id=v1"), ETAG),
            "key"
        )
        .await,
        Some(("by-versioned-identity".to_owned(), versioned_identity_etag))
    );
}

/// What release 1.2.5 wrote is read through every location that maps to its resource URI, also on a connection that
/// never set the mark of this release, and the trigger records the generation of every row that it changed.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_writes_of_release_1_2_5_are_read_at_every_location_of_their_resource_uri(service: &Service) {
    use crate::common::clients::metadata::types::{
        v1alpha::{self, ResourceLocationExt as _},
        v1beta::{self, ResourceLocationExt as _},
    };

    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let v1beta_client = service.metadata_v1beta_client(Interface::Grpc).await;
    let v1alpha_client = service.metadata_v1alpha_client(Interface::Grpc).await;
    let schema = Schema::shared();
    let address = random_address(service);
    let content_uri = format!("{address}?etag={ENCODED_ETAG}");
    let folder_uri = format!("{address}/");

    let address_etag = schema.write_as_release_1_2_5(&address, "key", "address");
    let content_etag = schema.write_as_release_1_2_5(&content_uri, "key", "content");
    let folder_etag = schema.write_as_release_1_2_5(&folder_uri, "key", "folder");

    let by_address = Some(("address".to_owned(), address_etag));
    let by_content = Some(("content".to_owned(), content_etag));
    let by_folder = Some(("folder".to_owned(), folder_etag));
    assert_eq!(
        read_value(&client, ResourceLocation::resource_address(&address), "key").await,
        by_address
    );
    assert_eq!(
        read_v1beta(&v1beta_client, v1beta::ResourceLocation::resource_address(&address)).await,
        by_address
    );
    assert_eq!(
        read_v1alpha(&v1alpha_client, v1alpha::ResourceLocation::resource_address(&address)).await,
        by_address
    );
    assert_eq!(
        read_v1beta(
            &v1beta_client,
            v1beta::ResourceLocation::resource_identity(&content_uri)
        )
        .await,
        by_content
    );
    assert_eq!(
        read_v1beta(
            &v1beta_client,
            v1beta::ResourceLocation::resource_identity(format!("{address}?version-id=v1&etag={ENCODED_ETAG}"))
        )
        .await,
        by_content
    );
    assert_eq!(
        read_value(
            &client,
            ResourceLocation::content_at_resource_address(&address, ETAG),
            "key"
        )
        .await,
        by_content
    );
    assert_eq!(
        read_value(
            &client,
            ResourceLocation::content_at_resource_address(format!("{address}?version-id=v1"), ETAG),
            "key"
        )
        .await,
        by_content
    );
    assert_eq!(
        read_value(&client, ResourceLocation::folder_address(&address), "key").await,
        by_folder
    );
    assert_eq!(
        read_value(&client, ResourceLocation::folder_address(&folder_uri), "key").await,
        by_folder
    );
    assert_eq!(
        read_value(
            &client,
            ResourceLocation::resource_address(format!("{address}?version-id=v1")),
            "key"
        )
        .await,
        None
    );
    assert_matches!(schema.state_of(&address, "key"), Some((_, false)));
    assert_matches!(schema.state_of(&content_uri, "key"), Some((_, false)));
    assert_matches!(schema.state_of(&folder_uri, "key"), Some((_, false)));
}

/// A write of this release wins over an earlier write of release 1.2.5, and a later write of release 1.2.5 wins over
/// it, as after a rollback; release 1.2.5 reads what this release wrote with the same etag, also once this release
/// runs again.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_latest_write_wins_across_releases(service: &Service) {
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let schema = Schema::shared();
    let address = random_address(service);
    let content_uri = format!("{address}?etag={ENCODED_ETAG}");
    let content = ResourceLocation::content_at_resource_address(&address, ETAG);
    let versioned_content = ResourceLocation::content_at_resource_address(format!("{address}?version-id=v1"), ETAG);

    schema.write_as_release_1_2_5(&content_uri, "key", "1.2.5-first");
    let first_gen = schema.state_of(&content_uri, "key").map(|(gen, _)| gen);
    let current_etag = write(&client, versioned_content.clone(), "key", "1.2.6", None)
        .await
        .expect("write failed");
    let after_write = read_value(&client, versioned_content.clone(), "key").await;
    let read_by_release_1_2_5 = schema.read_as_release_1_2_5(&content_uri, "key");
    let gen_after_write = schema.state_of(&content_uri, "key").map(|(gen, _)| gen);
    let rollback_etag = schema.write_as_release_1_2_5(&content_uri, "key", "1.2.5-after-rollback");
    let after_rollback = read_value(&client, versioned_content.clone(), "key").await;
    let at_other_location = read_value(&client, content.clone(), "key").await;
    let reupgrade_etag = write(&client, versioned_content.clone(), "key", "1.2.6-again", None)
        .await
        .expect("write failed");
    let after_reupgrade = read_value(&client, versioned_content.clone(), "key").await;
    schema.delete_as_release_1_2_5(&content_uri, "key");
    let after_delete_by_release_1_2_5 = read_value(&client, versioned_content, "key").await;

    assert_eq!(after_write, Some(("1.2.6".to_owned(), current_etag.clone())));
    assert_eq!(read_by_release_1_2_5, Some(("1.2.6".to_owned(), current_etag)));
    assert_eq!(
        gen_after_write, first_gen,
        "a write of this release changed the generation"
    );
    assert_eq!(
        after_rollback,
        Some(("1.2.5-after-rollback".to_owned(), rollback_etag.clone()))
    );
    assert_eq!(
        at_other_location,
        Some(("1.2.5-after-rollback".to_owned(), rollback_etag))
    );
    assert_eq!(after_reupgrade, Some(("1.2.6-again".to_owned(), reupgrade_etag)));
    assert_eq!(after_delete_by_release_1_2_5, None);
    assert_matches!(schema.state_of(&content_uri, "key"), Some((_, true)));
}

/// A batch write of this release marks its transaction, so the trigger records none of its changes, and an entry whose
/// precondition fails creates or changes no row.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_update_batch_records_no_state(service: &Service) {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest, UpdateMetadataBatchRequestEntry,
        UpdateMetadataBatchResponseEntry,
    };

    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let schema = Schema::shared();
    let address = random_address(service);
    let location = ResourceLocation::resource_address(&address);
    let existing_etag = write(&client, location.clone(), "existing", "existing", None)
        .await
        .expect("write failed");
    let stale_etag = Some(STALE_ETAG.to_owned());

    let updated = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry_of_key(location.clone(), "written"),
                UpdateMetadataBatchRequestEntry {
                    expected_etag: stale_etag.clone(),
                    ..update_entry_of_key(location.clone(), "existing")
                },
                UpdateMetadataBatchRequestEntry {
                    expected_etag: stale_etag,
                    ..update_entry_of_key(location.clone(), "missing")
                },
            ],
        })
        .await
        .expect("update metadata batch failed");

    assert_matches!(
        updated.results.as_slice(),
        [
            UpdateMetadataBatchResponseEntry {
                outcome: Some(Outcome::Success(_)),
                ..
            },
            UpdateMetadataBatchResponseEntry {
                outcome: Some(Outcome::Error(existing)),
                ..
            },
            UpdateMetadataBatchResponseEntry {
                outcome: Some(Outcome::Error(missing)),
                ..
            },
        ] if existing.code == failed_precondition_code() && missing.code == failed_precondition_code()
    );
    assert_eq!(
        read_value(&client, location, "existing").await,
        Some(("existing".to_owned(), existing_etag.clone()))
    );
    assert_eq!(
        schema.read_as_release_1_2_5(&address, "existing"),
        Some(("existing".to_owned(), existing_etag))
    );
    assert_eq!(schema.resource_keys(&address), ["existing", "written"]);
    assert_eq!(schema.location_keys(&address), ["existing", "written"]);
    assert_eq!(schema.count_states(&[address]), 0);
}

/// A batch delete of this release marks its transaction, so the trigger records none of its changes, and an entry whose
/// precondition fails creates or deletes no row.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_batch_records_no_state(service: &Service) {
    use crate::common::clients::metadata::types::v1beta2::{
        delete_metadata_batch_response_entry::Outcome, DeleteMetadataBatchRequest, DeleteMetadataBatchRequestEntry,
        DeleteMetadataBatchResponseEntry,
    };

    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let schema = Schema::shared();
    let address = random_address(service);
    let location = ResourceLocation::resource_address(&address);
    write(&client, location.clone(), "deleted", "deleted", None)
        .await
        .expect("write failed");
    let existing_etag = write(&client, location.clone(), "existing", "existing", None)
        .await
        .expect("write failed");
    let delete_entry = |key: &str, expected_etag: Option<&str>| DeleteMetadataBatchRequestEntry {
        resource_location: Some(location.clone()),
        user_metadata_key: key.into(),
        expected_etag: expected_etag.map(str::to_owned),
        namespace: None,
    };

    let deleted = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![
                delete_entry("deleted", None),
                delete_entry("existing", Some(STALE_ETAG)),
                delete_entry("missing", Some(STALE_ETAG)),
            ],
        })
        .await
        .expect("delete metadata batch failed");

    assert_matches!(
        deleted.results.as_slice(),
        [
            DeleteMetadataBatchResponseEntry {
                outcome: Some(Outcome::Success(_)),
                ..
            },
            DeleteMetadataBatchResponseEntry {
                outcome: Some(Outcome::Error(existing)),
                ..
            },
            DeleteMetadataBatchResponseEntry {
                outcome: Some(Outcome::Error(missing)),
                ..
            },
        ] if existing.code == failed_precondition_code() && missing.code == failed_precondition_code()
    );
    assert_eq!(
        read_value(&client, location.clone(), "existing").await,
        Some(("existing".to_owned(), existing_etag.clone()))
    );
    assert_eq!(
        schema.read_as_release_1_2_5(&address, "existing"),
        Some(("existing".to_owned(), existing_etag))
    );
    assert_eq!(schema.resource_keys(&address), ["existing"]);
    assert_eq!(schema.location_keys(&address), ["existing"]);
    assert_eq!(schema.count_states(&[address]), 0);
}

/// A delete of a versioned resource address, which release 1.2.5 kept under the plain resource address, leaves the value
/// of the plain resource address and its row of release 1.2.5.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_of_the_versioned_address_leaves_the_plain_address(service: &Service) {
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let schema = Schema::shared();
    let address = random_address(service);
    let plain = ResourceLocation::resource_address(&address);
    let versioned = ResourceLocation::resource_address(format!("{address}?version-id=v1"));
    let plain_etag = write(&client, plain.clone(), "key", "plain", None)
        .await
        .expect("write failed");
    write(&client, versioned.clone(), "key", "versioned", None)
        .await
        .expect("write failed");

    let deleted = delete(&client, versioned.clone(), "key", None).await;

    assert_eq!(deleted, Ok(()));
    assert_eq!(read_value(&client, versioned, "key").await, None);
    assert_eq!(
        read_value(&client, plain, "key").await,
        Some(("plain".to_owned(), plain_etag))
    );
    assert_eq!(schema.resource_keys(&address), ["key"]);
}

/// A delete of a location with a resource URI deletes the row of the location and the row of release 1.2.5.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_delete_of_the_plain_address_deletes_its_row_and_the_row_of_release_1_2_5(service: &Service) {
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let schema = Schema::shared();
    let address = random_address(service);
    let plain = ResourceLocation::resource_address(&address);
    write(&client, plain.clone(), "key", "plain", None)
        .await
        .expect("write failed");

    let deleted = delete(&client, plain.clone(), "key", None).await;

    assert_eq!(deleted, Ok(()));
    assert_eq!(read_value(&client, plain, "key").await, None);
    assert_eq!(schema.resource_keys(&address), Vec::<String>::new());
    assert_eq!(schema.location_keys(&address), Vec::<String>::new());
}

/// A write of release 1.2.5 that follows a write of this release through a v1beta resource identity, as during a
/// rolling upgrade or after a rollback, is read through the identity and through the content at the plain and the
/// versioned address with the etag of the identity.
#[rstest]
#[case::identity("")]
#[case::versioned_identity("version-id=v1&")]
#[test_log::test(tokio::test)]
async fn test_write_of_release_1_2_5_after_an_identity_write_is_read_at_every_location(
    service: &Service,
    #[case] version_query: &str,
) {
    use crate::common::clients::metadata::types::v1beta::{self, ResourceLocationExt as _};

    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let v1beta_client = service.metadata_v1beta_client(Interface::Grpc).await;
    let schema = Schema::shared();
    let address = random_address(service);
    let identity = v1beta::ResourceLocation::resource_identity(format!("{address}?{version_query}etag={ENCODED_ETAG}"));
    v1beta_client
        .set_metadata_value(identity.clone(), "key", string_value("1.2.6"))
        .await
        .expect("write failed");

    let etag = schema.write_as_release_1_2_5(&format!("{address}?etag={ENCODED_ETAG}"), "key", "1.2.5");

    let expected = Some(("1.2.5".to_owned(), etag));
    assert_eq!(read_v1beta(&v1beta_client, identity).await, expected);
    assert_eq!(
        read_value(
            &client,
            ResourceLocation::content_at_resource_address(&address, ETAG),
            "key",
        )
        .await,
        expected
    );
    assert_eq!(
        read_value(
            &client,
            ResourceLocation::content_at_resource_address(format!("{address}?version-id=v1"), ETAG),
            "key",
        )
        .await,
        expected
    );
}

/// A delete of this release through a v1beta resource identity deletes the row of release 1.2.5 of its resource URI,
/// so that neither a location of that resource URI nor release 1.2.5 reads the value of release 1.2.5 again.
#[rstest]
#[case::identity("")]
#[case::versioned_identity("version-id=v1&")]
#[test_log::test(tokio::test)]
async fn test_identity_delete_removes_the_write_of_release_1_2_5(service: &Service, #[case] version_query: &str) {
    use crate::common::clients::metadata::types::v1beta::{
        self, delete_metadata_batch_response_entry::Outcome, DeleteMetadataBatchRequest,
        DeleteMetadataBatchRequestEntry, ResourceLocationExt as _,
    };

    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let v1beta_client = service.metadata_v1beta_client(Interface::Grpc).await;
    let schema = Schema::shared();
    let address = random_address(service);
    let content_uri = format!("{address}?etag={ENCODED_ETAG}");
    schema.write_as_release_1_2_5(&content_uri, "key", "1.2.5");

    let deleted = v1beta_client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![DeleteMetadataBatchRequestEntry {
                resource_location: Some(v1beta::ResourceLocation::resource_identity(format!(
                    "{address}?{version_query}etag={ENCODED_ETAG}"
                ))),
                user_metadata_key: "key".into(),
                expected_etag: None,
                namespace: None,
            }],
        })
        .await
        .expect("delete metadata batch failed");

    assert_matches!(
        deleted.results.as_slice(),
        [entry] if matches!(entry.outcome, Some(Outcome::Success(_)))
    );
    assert_eq!(
        read_v1beta(
            &v1beta_client,
            v1beta::ResourceLocation::resource_identity(&content_uri),
        )
        .await,
        None
    );
    assert_eq!(
        read_v1beta(
            &v1beta_client,
            v1beta::ResourceLocation::resource_identity(format!("{address}?version-id=v1&etag={ENCODED_ETAG}")),
        )
        .await,
        None
    );
    assert_eq!(
        read_value(
            &client,
            ResourceLocation::content_at_resource_address(&address, ETAG),
            "key",
        )
        .await,
        None
    );
    assert_eq!(
        read_value(
            &client,
            ResourceLocation::content_at_resource_address(format!("{address}?version-id=v1"), ETAG),
            "key",
        )
        .await,
        None
    );
    assert_eq!(schema.read_as_release_1_2_5(&content_uri, "key"), None);
}

/// A conditional write with the etag that a read of the location returns writes the value, whether the read returns the
/// row of the location or the row of release 1.2.5 that the location falls back to.
#[rstest]
#[case::content_with_a_row_of_release_1_2_5(Stored::ContentInARowOfRelease125)]
#[case::content_with_a_row_of_its_own(Stored::Content)]
#[case::versioned_address_with_a_row_of_its_own(Stored::VersionedAddress)]
#[test_log::test(tokio::test)]
async fn test_conditional_write_with_the_etag_that_a_read_returns_is_written(
    service: &Service,
    #[case] stored: Stored,
) {
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let (location, etag) = stored.store(&client, &random_address(service)).await;

    let written = write(&client, location.clone(), "key", "written", Some(etag)).await;

    assert_eq!(
        read_value(&client, location, "key").await,
        Some(("written".to_owned(), written.expect("the conditional write failed")))
    );
}

/// A conditional write of the content at a resource address whose key has only the row of release 1.2.5 writes that
/// row, so a replica of release 1.2.5 reads the written value.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_conditional_write_over_a_row_of_release_1_2_5_is_read_by_release_1_2_5(service: &Service) {
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let address = random_address(service);
    let (location, etag) = Stored::ContentInARowOfRelease125.store(&client, &address).await;

    let written = write(&client, location, "key", "written", Some(etag)).await;

    assert_eq!(
        Schema::shared().read_as_release_1_2_5(&format!("{address}?etag={ENCODED_ETAG}"), "key"),
        Some(("written".to_owned(), written.expect("the conditional write failed")))
    );
}

/// A conditional write with an etag other than the one that a read of the location returns leaves the value.
#[rstest]
#[case::content_with_a_row_of_release_1_2_5(Stored::ContentInARowOfRelease125)]
#[case::content_with_a_row_of_its_own(Stored::Content)]
#[case::versioned_address_with_a_row_of_its_own(Stored::VersionedAddress)]
#[test_log::test(tokio::test)]
async fn test_conditional_write_with_a_stale_etag_is_rejected(service: &Service, #[case] stored: Stored) {
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let (location, etag) = stored.store(&client, &random_address(service)).await;

    let written = write(&client, location.clone(), "key", "written", Some(STALE_ETAG.to_owned())).await;

    assert_eq!(written, Err(failed_precondition_code()));
    assert_eq!(
        read_value(&client, location, "key").await,
        Some(("stored".to_owned(), etag))
    );
}

/// A conditional write of a missing value fails, whether the location has a resource URI or not.
#[rstest]
#[case::content(Stored::Content)]
#[case::versioned_address(Stored::VersionedAddress)]
#[test_log::test(tokio::test)]
async fn test_conditional_write_of_a_missing_value_is_rejected(service: &Service, #[case] stored: Stored) {
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let location = stored.location(&random_address(service));

    let written = write(&client, location.clone(), "key", "written", Some(STALE_ETAG.to_owned())).await;

    assert_eq!(written, Err(failed_precondition_code()));
    assert_eq!(read_value(&client, location, "key").await, None);
}

/// A conditional delete with the etag that a read of the location returns deletes the value and the row of release
/// 1.2.5 of the content.
#[rstest]
#[case::content_with_a_row_of_its_own(Stored::Content)]
#[case::versioned_address_with_a_row_of_its_own(Stored::VersionedAddress)]
#[test_log::test(tokio::test)]
async fn test_conditional_delete_with_the_etag_that_a_read_returns_deletes_the_value(
    service: &Service,
    #[case] stored: Stored,
) {
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let address = random_address(service);
    let (location, etag) = stored.store(&client, &address).await;

    let deleted = delete(&client, location.clone(), "key", Some(etag)).await;

    assert_eq!(deleted, Ok(()));
    assert_eq!(read_value(&client, location, "key").await, None);
    assert_eq!(
        Schema::shared().resource_keys(&format!("{address}?etag={ENCODED_ETAG}")),
        Vec::<String>::new()
    );
}

/// A conditional delete with an etag other than the one that a read of the location returns leaves the value.
#[rstest]
#[case::content_with_a_row_of_its_own(Stored::Content)]
#[case::versioned_address_with_a_row_of_its_own(Stored::VersionedAddress)]
#[test_log::test(tokio::test)]
async fn test_conditional_delete_with_a_stale_etag_is_rejected(service: &Service, #[case] stored: Stored) {
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let (location, etag) = stored.store(&client, &random_address(service)).await;

    let deleted = delete(&client, location.clone(), "key", Some(STALE_ETAG.to_owned())).await;

    assert_eq!(deleted, Err(failed_precondition_code()));
    assert_eq!(
        read_value(&client, location, "key").await,
        Some(("stored".to_owned(), etag))
    );
}

/// A conditional delete of a missing value fails, whether the location has a resource URI or not.
#[rstest]
#[case::content(Stored::Content)]
#[case::versioned_address(Stored::VersionedAddress)]
#[test_log::test(tokio::test)]
async fn test_conditional_delete_of_a_missing_value_is_rejected(service: &Service, #[case] stored: Stored) {
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;

    let deleted = delete(
        &client,
        stored.location(&random_address(service)),
        "key",
        Some(STALE_ETAG.to_owned()),
    )
    .await;

    assert_eq!(deleted, Err(failed_precondition_code()));
}

/// An unconditional delete of a missing value succeeds, whether the location has a resource URI or not.
#[rstest]
#[case::content(Stored::Content)]
#[case::versioned_address(Stored::VersionedAddress)]
#[test_log::test(tokio::test)]
async fn test_unconditional_delete_of_a_missing_value_succeeds(service: &Service, #[case] stored: Stored) {
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;

    let deleted = delete(&client, stored.location(&random_address(service)), "key", None).await;

    assert_eq!(deleted, Ok(()));
}

/// A listing merges the rows of the location with the rows of release 1.2.5 of its resource URI by the generation of
/// each key, across pages, and a key that release 1.2.5 deleted since this release wrote it is gone, even when a page
/// holds only such keys. A versioned resource address lists its own rows alone.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_listing_merges_the_rows_of_both_releases_across_pages(
    service: &Service,
    #[values(1, 2, 100)] page_size: usize,
) {
    use crate::common::clients::metadata::types::v1alpha::{self, QueryMetadataRequest, ResourceLocationExt as _};

    let client = service.metadata_v1beta2_client(Interface::Rest).await;
    let v1alpha_client = service.metadata_v1alpha_client(Interface::Rest).await;
    let schema = Schema::shared();
    let address = random_address(service);
    let content_uri = format!("{address}?etag={ENCODED_ETAG}");
    let content = ResourceLocation::content_at_resource_address(&address, ETAG);
    let versioned_content = ResourceLocation::content_at_resource_address(format!("{address}?version-id=v1"), ETAG);
    let versioned_identity = format!("{address}?version-id=v1&etag={ENCODED_ETAG}");
    schema.write_as_release_1_2_5(&content_uri, "a-previous", "a");
    write(&client, versioned_content.clone(), "b-current", "b", None)
        .await
        .expect("write failed");
    write(&client, versioned_content.clone(), "c-overwritten", "c-1.2.6", None)
        .await
        .expect("write failed");
    schema.write_as_release_1_2_5(&content_uri, "c-overwritten", "c-1.2.5");
    write(&client, versioned_content.clone(), "d-deleted", "deleted", None)
        .await
        .expect("write failed");
    schema.delete_as_release_1_2_5(&content_uri, "d-deleted");
    write(&client, versioned_content.clone(), "e-deleted", "deleted", None)
        .await
        .expect("write failed");
    schema.delete_as_release_1_2_5(&content_uri, "e-deleted");
    write(&client, content.clone(), "f-other-location", "f", None)
        .await
        .expect("write failed");
    write(&client, versioned_content.clone(), "g-current", "g", None)
        .await
        .expect("write failed");
    write(
        &client,
        ResourceLocation::resource_address(format!("{address}?version-id=v1")),
        "h-versioned-address",
        "h",
        None,
    )
    .await
    .expect("write failed");

    let listed = v1alpha_client
        .query_metadata_with_page_size_hint_sorted(
            QueryMetadataRequest {
                resource_location: Some(v1alpha::ResourceLocation::resource_identity(versioned_identity)),
                namespace: None,
            },
            page_size,
        )
        .await
        .expect("query metadata failed")
        .results
        .into_iter()
        .map(|entry| {
            (
                entry.user_metadata_key,
                entry.user_metadata.and_then(|value| value.value).map(string_of),
            )
        })
        .collect::<Vec<_>>();
    let listed_versioned_address = list(
        &client,
        ResourceLocation::resource_address(format!("{address}?version-id=v1")),
    )
    .await;

    assert_eq!(
        listed,
        [
            ("a-previous", "a"),
            ("b-current", "b"),
            ("c-overwritten", "c-1.2.5"),
            ("f-other-location", "f"),
            ("g-current", "g"),
        ]
        .map(|(key, value)| (key.to_owned(), Some(value.to_owned())))
    );
    assert_eq!(
        listed_versioned_address,
        [("h-versioned-address".to_owned(), "h".to_owned())]
    );
}

/// The rows that the image of release 1.2.5 wrote, see `fixtures/metadata_release_1_2_5`, keep their resource URI
/// hash and are read by this release through the request locations that wrote them, and the version-id identities
/// among them also through the content at the versioned and the plain address; the requests that release 1.2.5
/// rejected are rejected as well. This release does not read the rows whose resource etag has `%26` or `%3D`, which
/// release 1.2.5 stored decoded, nor the rows whose resource etag has a literal `+`, which release 1.2.5 stored as a
/// space, nor the rows that release 1.2.5 wrote through a resource address with a version-id under the plain address,
/// which this release keeps apart.
#[test_log::test(tokio::test)]
async fn test_rows_of_the_release_1_2_5_image_are_read_through_the_locations_that_wrote_them() {
    let fixture = Release125Fixture::load();
    let schema = Schema::create_temporary();
    fixture.seed(&schema);

    let service = fixture.start_service(&schema);

    let clients = Release125Clients::connect(&service).await;
    assert_eq!(
        fixture.computed_resource_uri_hashes(),
        fixture.stored_resource_uri_hashes()
    );
    assert_eq!(
        clients.read_each(&fixture.entries_read_by_this_release()).await,
        fixture.stored_values_of(&fixture.entries_read_by_this_release())
    );
    assert_eq!(
        clients.read_each(&fixture.entries_missed_by_this_release()).await,
        [
            ("b03", None),
            ("b11", None),
            ("a05", None),
            ("s06", None),
            ("s08", None)
        ]
    );
    assert_eq!(
        clients
            .read_content_of_each_version_identity(&fixture.entries_read_by_this_release())
            .await,
        [
            (
                "b23",
                Some(fixture.stored_value_of("b23")),
                Some(fixture.stored_value_of("b23"))
            ),
            (
                "b24",
                Some(fixture.stored_value_of("b24")),
                Some(fixture.stored_value_of("b24"))
            ),
        ]
    );
    assert_eq!(
        clients.write_each(&fixture.rejected).await,
        fixture.expected_rejections()
    );
}

/// Every kind of location of every metadata API version stores its value under its encoded resource location in
/// `metadata_v2`, `0` for a resource address, `1` for the content at a resource address and `2` for a folder address,
/// each component prefixed with its length, and the locations with a resource URI also under the key of the metadata
/// table that release 1.2.5 reads after a rollback: the plain address and the address with an etag query, which is the
/// plain address, the content at every address, the resource identity with and without a version, and the folder
/// address. The versioned address has no key in the metadata table.
#[test_log::test(tokio::test)]
async fn test_metadata_of_every_location_kind_keeps_its_stored_key() {
    use crate::common::clients::metadata::types::{
        v1alpha::{self, ResourceLocationExt as _},
        v1beta::{self, ResourceLocationExt as _},
        v1beta2::UpdateMetadataBatchRequest,
    };

    let schema = Schema::create_temporary();
    let service = schema.start_service();
    let v1alpha_client = service.metadata_v1alpha_client(Interface::Grpc).await;
    let v1beta_client = service.metadata_v1beta_client(Interface::Grpc).await;
    let v1beta2_client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let folder = random_address(&service);
    let address = format!("{folder}/object");
    let version = format!("{address}?version-id=v1");
    let etag_address = format!("{address}?etag={ENCODED_ETAG}");
    let version_key = format!("{address}?version-id=v1");
    let etag_key = format!("{address}?etag={ENCODED_ETAG}");
    let folder_key = format!("{folder}/");
    let mut expected_rows = vec![
        (folder_key.clone(), "folder".to_owned(), encoded("folder")),
        (address.clone(), "o".to_owned(), encoded("o")),
        (address.clone(), "o1-etag".to_owned(), encoded("o1-etag")),
        (address.clone(), "v1beta-o".to_owned(), encoded("v1beta-o")),
        (etag_key.clone(), "etag-identity".to_owned(), encoded("etag-identity")),
        (etag_key.clone(), "identity".to_owned(), encoded("identity")),
        (etag_key.clone(), "o1-etag-e".to_owned(), encoded("o1-etag-e")),
        (etag_key.clone(), "o1e".to_owned(), encoded("o1e")),
        (etag_key.clone(), "oe".to_owned(), encoded("oe")),
    ];
    expected_rows.sort();
    let mut expected_locations = vec![
        (encoded_location(0, &[&address]), "o".to_owned(), encoded("o")),
        (
            encoded_location(0, &[&address]),
            "v1beta-o".to_owned(),
            encoded("v1beta-o"),
        ),
        (encoded_location(0, &[&version_key]), "o1".to_owned(), encoded("o1")),
        (
            encoded_location(0, &[&address]),
            "o1-etag".to_owned(),
            encoded("o1-etag"),
        ),
        (
            encoded_location(1, &[&address, ETAG]),
            "etag-identity".to_owned(),
            encoded("etag-identity"),
        ),
        (encoded_location(1, &[&address, ETAG]), "oe".to_owned(), encoded("oe")),
        (
            encoded_location(1, &[&version_key, ETAG]),
            "identity".to_owned(),
            encoded("identity"),
        ),
        (
            encoded_location(1, &[&version_key, ETAG]),
            "o1e".to_owned(),
            encoded("o1e"),
        ),
        (
            encoded_location(1, &[&address, ETAG]),
            "o1-etag-e".to_owned(),
            encoded("o1-etag-e"),
        ),
        (
            encoded_location(2, &[&folder_key]),
            "folder".to_owned(),
            encoded("folder"),
        ),
    ];
    expected_locations.sort();

    v1beta2_client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![
                update_entry_of_key(ResourceLocation::resource_address(&address), "o"),
                update_entry_of_key(ResourceLocation::resource_address(&version), "o1"),
                update_entry_of_key(ResourceLocation::resource_address(&etag_address), "o1-etag"),
                update_entry_of_key(ResourceLocation::content_at_resource_address(&address, ETAG), "oe"),
                update_entry_of_key(ResourceLocation::content_at_resource_address(&version, ETAG), "o1e"),
                update_entry_of_key(
                    ResourceLocation::content_at_resource_address(&etag_address, ETAG),
                    "o1-etag-e",
                ),
            ],
        })
        .await
        .expect("update metadata batch failed");
    v1beta_client
        .set_metadata_value(
            v1beta::ResourceLocation::resource_address(&address),
            "v1beta-o",
            string_value("v1beta-o"),
        )
        .await
        .expect("write failed");
    v1beta_client
        .set_metadata_value(
            v1beta::ResourceLocation::resource_identity(format!("{version}&etag={ENCODED_ETAG}")),
            "identity",
            string_value("identity"),
        )
        .await
        .expect("write failed");
    v1alpha_client
        .set_metadata_value(
            v1alpha::ResourceLocation::resource_identity(&etag_address),
            "etag-identity",
            string_value("etag-identity"),
        )
        .await
        .expect("write failed");
    v1alpha_client
        .set_metadata_value(
            v1alpha::ResourceLocation::folder_address(&folder),
            "folder",
            string_value("folder"),
        )
        .await
        .expect("write failed");

    assert_eq!(schema.rows(), expected_rows);
    assert_eq!(schema.location_rows(), expected_locations);
}

/// A replica of release 1.2.5 that updates the row of a key while an upsert of this release waits to lock it gives the
/// row a new version, which the statement of the upsert no longer matches. The upsert updates the row in a new
/// statement instead of failing.
#[test_log::test(tokio::test)]
async fn test_upsert_of_a_key_that_an_earlier_release_writes_meanwhile_updates_its_row() {
    let schema = Schema::create_temporary();
    let service = schema.start_service();
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let location = ResourceLocation::resource_address(random_address(&service));
    write(&client, location.clone(), "key", "before", None)
        .await
        .expect("write failed");
    let resource_uri = schema.rows_of_key("key").remove(0).0;
    let (release_1_2_5, _) = schema.write_as_release_1_2_5_once_waited_for(&resource_uri, "key", "earlier");

    let written = tokio::time::timeout(
        Duration::from_secs(60),
        write(&client, location.clone(), "key", "current", None),
    )
    .await
    .expect("the upsert did not finish");
    release_1_2_5.join().expect("release 1.2.5 failed");

    let etag = written.expect("the upsert failed");
    assert_eq!(
        read_value(&client, location, "key").await,
        Some(("current".to_owned(), etag.clone()))
    );
    assert_eq!(
        schema.read_as_release_1_2_5(&resource_uri, "key"),
        Some(("current".to_owned(), etag))
    );
}

/// A write whose location cannot be written leaves the row of release 1.2.5 as it was, since both are written in one
/// transaction.
#[test_log::test(tokio::test)]
async fn test_failed_write_of_a_location_leaves_the_row_of_the_previous_release_unchanged() {
    use crate::common::clients::metadata::types::v1beta2::batch_error_entry::Code;

    let schema = Schema::create_temporary();
    let service = schema.start_service();
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let location = ResourceLocation::resource_address(random_address(&service));
    let before_etag = write(&client, location.clone(), "key", "before", None)
        .await
        .expect("write failed");
    let rows_before = schema.rows_of_key_with_etags("key");
    schema.execute_batch(
        "CREATE FUNCTION {schema}.fail_location_write() RETURNS trigger LANGUAGE plpgsql \
            AS $$ BEGIN RAISE EXCEPTION 'location write failed'; END $$; \
         CREATE TRIGGER fail_location_write BEFORE INSERT OR UPDATE ON {schema}.metadata_v2 \
            FOR EACH ROW EXECUTE FUNCTION {schema}.fail_location_write()",
    );

    let failed = write(&client, location.clone(), "key", "after", None).await;

    assert_eq!(failed, Err(Code::Internal as i32));
    assert_eq!(schema.rows_of_key_with_etags("key"), rows_before);
    assert_eq!(
        read_value(&client, location, "key").await,
        Some(("before".to_owned(), before_etag))
    );
}

/// A conditional delete whose row release 1.2.5 is writing waits for that write and then fails on the etag that it
/// gave the row, rather than deleting the value of release 1.2.5.
#[test_log::test(tokio::test)]
async fn test_conditional_delete_keeps_a_write_of_the_previous_release_that_it_waits_for() {
    let schema = Schema::create_temporary();
    let service = schema.start_service();
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let location = ResourceLocation::resource_address(random_address(&service));
    let before_etag = write(&client, location.clone(), "key", "before", None)
        .await
        .expect("write failed");
    let resource_uri = schema.rows_of_key("key").remove(0).0;
    let (release_1_2_5, release_1_2_5_etag) =
        schema.write_as_release_1_2_5_once_waited_for(&resource_uri, "key", "previous");

    let deleted = tokio::time::timeout(
        Duration::from_secs(60),
        delete(&client, location.clone(), "key", Some(before_etag)),
    )
    .await
    .expect("the delete did not finish");
    release_1_2_5.join().expect("release 1.2.5 failed");

    assert_eq!(deleted, Err(failed_precondition_code()));
    assert_eq!(
        read_value(&client, location, "key").await,
        Some(("previous".to_owned(), release_1_2_5_etag))
    );
    assert_eq!(schema.rows_of_key("key"), [(resource_uri, encoded("previous"))]);
}

/// A write of a location whose row of the metadata table release 1.2.5 is writing waits for that write and then
/// replaces it, so that the other location of the row reads the value of the write afterwards rather than its own
/// older value or the value of release 1.2.5.
#[test_log::test(tokio::test)]
async fn test_write_of_a_location_after_a_write_of_the_previous_release_that_it_waits_for_is_read_at_the_other_location(
) {
    let schema = Schema::create_temporary();
    let service = schema.start_service();
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let path = random_address(&service);
    let resource = ResourceLocation::resource_address(format!("{path}/"));
    let folder = ResourceLocation::folder_address(&path);
    write(&client, resource.clone(), "key", "resource", None)
        .await
        .expect("write failed");
    write(&client, folder.clone(), "key", "folder", None)
        .await
        .expect("write failed");
    let resource_uri = schema.rows_of_key("key").remove(0).0;
    let (release_1_2_5, _) = schema.write_as_release_1_2_5_once_waited_for(&resource_uri, "key", "previous");

    let written = tokio::time::timeout(
        Duration::from_secs(60),
        write(&client, resource.clone(), "key", "rewritten", None),
    )
    .await
    .expect("the write did not finish");
    release_1_2_5.join().expect("release 1.2.5 failed");

    let etag = written.expect("the write failed");
    assert_eq!(
        read_value(&client, resource, "key").await,
        Some(("rewritten".to_owned(), etag.clone()))
    );
    assert_eq!(
        read_value(&client, folder, "key").await,
        Some(("rewritten".to_owned(), etag))
    );
    assert_eq!(schema.rows_of_key("key"), [(resource_uri, encoded("rewritten"))]);
}

/// A delete of a location whose row of the metadata table release 1.2.5 is writing waits for that write and then
/// deletes the row, so that the other location of the row reads no value afterwards rather than its own older value or
/// the value of release 1.2.5.
#[test_log::test(tokio::test)]
async fn test_delete_of_a_location_after_a_write_of_the_previous_release_that_it_waits_for_is_read_at_the_other_location(
) {
    let schema = Schema::create_temporary();
    let service = schema.start_service();
    let client = service.metadata_v1beta2_client(Interface::Grpc).await;
    let path = random_address(&service);
    let resource = ResourceLocation::resource_address(format!("{path}/"));
    let folder = ResourceLocation::folder_address(&path);
    write(&client, resource.clone(), "key", "resource", None)
        .await
        .expect("write failed");
    write(&client, folder.clone(), "key", "folder", None)
        .await
        .expect("write failed");
    let resource_uri = schema.rows_of_key("key").remove(0).0;
    let (release_1_2_5, _) = schema.write_as_release_1_2_5_once_waited_for(&resource_uri, "key", "previous");

    let deleted = tokio::time::timeout(Duration::from_secs(60), delete(&client, resource.clone(), "key", None))
        .await
        .expect("the delete did not finish");
    release_1_2_5.join().expect("release 1.2.5 failed");

    assert_eq!(deleted, Ok(()));
    assert_eq!(read_value(&client, resource, "key").await, None);
    assert_eq!(read_value(&client, folder, "key").await, None);
    assert_eq!(schema.rows_of_key("key"), Vec::<(String, Vec<u8>)>::new());
}

/// A PostgreSQL schema that the metadata backend of a service keeps its tables in.
struct Schema {
    name: String,
    /// Whether the schema is dropped with everything in it once the test passed.
    temporary: bool,
}

impl Schema {
    /// The schema of [`service`], which the tests share.
    fn shared() -> Self {
        common::env::get_env().unwrap_postgres().create_schema(SCHEMA);

        Self {
            name: SCHEMA.to_owned(),
            temporary: false,
        }
    }

    /// A schema of its own for a test, for a test that reads every row of a table or changes a table.
    fn create_temporary() -> Self {
        let name = format!("{SCHEMA}_{}", get_random_alphanumeric_string(16).to_lowercase());
        common::env::get_env().unwrap_postgres().create_schema(&name);

        Self { name, temporary: true }
    }

    /// Starts a service whose metadata backend keeps its tables in this schema.
    fn start_service(&self) -> Service {
        Service::builder()
            .enable_s3(true)
            .enable_postgres_metadata_in_schema(&self.name)
            .start()
    }

    /// Writes `value` to `key` of the resource URI `uri` as release 1.2.5 does and returns the etag of the write.
    fn write_as_release_1_2_5(&self, uri: &str, key: &str, value: &str) -> String {
        use storage_service::backend::metadata::utils::Digest;

        let etag = format!("\"{}\"", uuid::Uuid::new_v4());
        let statement = format!(
            "INSERT INTO {schema}.metadata(resource_uri_hash, resource_uri, namespace, metadata_key, metadata_value, etag) \
                VALUES ($1, $2, 'default', $3, $4, $5) \
                ON CONFLICT (resource_uri_hash, namespace, metadata_key) \
                    DO UPDATE SET metadata_value = EXCLUDED.metadata_value, etag = EXCLUDED.etag \
                    WHERE {schema}.metadata.resource_uri = EXCLUDED.resource_uri",
            schema = self.name
        );
        let (uri, key, value) = (uri.to_owned(), key.to_owned(), encoded(value));
        common::env::get_env().unwrap_postgres().with_client({
            let etag = etag.clone();
            move |client| {
                client
                    .execute(&statement, &[&Digest::compute(&uri), &uri, &key, &value, &etag])
                    .expect("failed to write as release 1.2.5")
            }
        });

        etag
    }

    /// Deletes `key` of the resource URI `uri` as release 1.2.5 does.
    fn delete_as_release_1_2_5(&self, uri: &str, key: &str) {
        use storage_service::backend::metadata::utils::Digest;

        let statement = format!(
            "DELETE FROM {}.metadata WHERE resource_uri_hash = $1 AND resource_uri = $2 AND namespace = 'default' \
                AND metadata_key = $3",
            self.name
        );
        let (uri, key) = (uri.to_owned(), key.to_owned());
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .execute(&statement, &[&Digest::compute(&uri), &uri, &key])
                .expect("failed to delete as release 1.2.5")
        });
    }

    /// Writes `value` to the existing row of `uri` and `key` as release 1.2.5 does, in a transaction that commits once
    /// another session waits for it, and returns the thread that runs the transaction and the etag of the write.
    fn write_as_release_1_2_5_once_waited_for(
        &self,
        uri: &str,
        key: &str,
        value: &str,
    ) -> (std::thread::JoinHandle<()>, String) {
        use std::sync::mpsc;

        use storage_service::backend::metadata::utils::Digest;

        let etag = format!("\"{}\"", uuid::Uuid::new_v4());
        let statement = format!(
            "UPDATE {}.metadata SET metadata_value = $3, etag = $4 \
                WHERE resource_uri_hash = $1 AND resource_uri = $2 AND namespace = 'default' AND metadata_key = $5",
            self.name
        );
        let (updated_sender, updated) = mpsc::channel();
        let mut conn = common::env::get_env().unwrap_postgres().create_client();
        let thread = std::thread::spawn({
            let (uri, key, value, etag) = (uri.to_owned(), key.to_owned(), encoded(value), etag.clone());
            let wait_until_blocking = Self {
                name: self.name.clone(),
                temporary: false,
            };
            move || {
                let mut tx = conn.transaction().expect("failed to start a transaction");
                let updated = tx
                    .execute(&statement, &[&Digest::compute(&uri), &uri, &value, &etag, &key])
                    .expect("failed to update the row as release 1.2.5 does");
                assert_eq!(updated, 1);
                let pid: i32 = tx
                    .query_one("SELECT pg_backend_pid()", &[])
                    .expect("failed to read the session")
                    .get(0);
                updated_sender.send(()).expect("failed to report the update");
                // The statement text of the waiting session is longer than what pg_stat_activity keeps, so it is
                // found as the session that this transaction blocks.
                wait_until_blocking.wait_until(&format!(
                    "SELECT (count(*) > 0)::int::text FROM pg_catalog.pg_stat_activity \
                        WHERE {pid} = ANY(pg_catalog.pg_blocking_pids(pid))"
                ));
                tx.commit().expect("failed to commit the write of release 1.2.5");
            }
        });
        updated.recv().expect("the row was not updated");

        (thread, etag)
    }

    /// Reads `key` of the resource URI `uri` as release 1.2.5 does, as its value and etag.
    fn read_as_release_1_2_5(&self, uri: &str, key: &str) -> Option<(String, String)> {
        use storage_service::backend::metadata::utils::{decode_value, Digest};

        let statement = format!(
            "SELECT metadata_value, etag FROM {}.metadata \
                WHERE resource_uri_hash = $1 AND resource_uri = $2 AND namespace = 'default' AND metadata_key = $3",
            self.name
        );
        let (uri, key) = (uri.to_owned(), key.to_owned());
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .query_opt(&statement, &[&Digest::compute(&uri), &uri, &key])
                .expect("failed to read as release 1.2.5")
                .map(|row| {
                    let value: Vec<u8> = row.get(0);

                    (string_of(decode_value(&value).expect("value is invalid")), row.get(1))
                })
        })
    }

    /// Returns the generation of `key` of the resource URI `uri` as text and whether it was deleted.
    fn state_of(&self, uri: &str, key: &str) -> Option<(String, bool)> {
        let statement = format!(
            "SELECT gen::text, deleted FROM {}.metadata_state \
                WHERE resource_uri = $1 AND namespace = 'default' AND metadata_key = $2",
            self.name
        );
        let (uri, key) = (uri.to_owned(), key.to_owned());
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .query_opt(&statement, &[&uri, &key])
                .expect("failed to read the state")
                .map(|row| (row.get(0), row.get(1)))
        })
    }

    /// Returns how many keys of the resource URIs `uris` the trigger recorded a state of.
    fn count_states(&self, uris: &[String]) -> i64 {
        let statement = format!(
            "SELECT count(*) FROM {}.metadata_state WHERE resource_uri = ANY($1)",
            self.name
        );
        let uris = uris.to_vec();
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .query_one(&statement, &[&uris])
                .expect("failed to count the states")
                .get(0)
        })
    }

    /// Returns the keys of the rows of release 1.2.5 of the resource URI `uri`, sorted.
    fn resource_keys(&self, uri: &str) -> Vec<String> {
        let statement = format!(
            "SELECT metadata_key FROM {}.metadata WHERE resource_uri = $1 ORDER BY 1",
            self.name
        );
        let uri = uri.to_owned();
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .query(&statement, &[&uri])
                .expect("failed to read the rows")
                .into_iter()
                .map(|row| row.get(0))
                .collect()
        })
    }

    /// Returns the keys of the rows of `metadata_v2` of the plain resource address `address`, sorted.
    fn location_keys(&self, address: &str) -> Vec<String> {
        let location = encoded_location(0, &[address]);
        let statement = format!(
            "SELECT metadata_key FROM {}.metadata_v2 WHERE resource_location = $1 ORDER BY 1",
            self.name
        );
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .query(&statement, &[&location])
                .expect("failed to read the rows")
                .into_iter()
                .map(|row| row.get(0))
                .collect()
        })
    }

    /// Returns the resource URI, the metadata key and the encoded value of every row of the metadata table, sorted.
    fn rows(&self) -> Vec<(String, String, Vec<u8>)> {
        let statement = format!(
            "SELECT resource_uri, metadata_key, metadata_value FROM {}.metadata",
            self.name
        );
        let mut rows = common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .query(&statement, &[])
                .expect("failed to read the rows")
                .into_iter()
                .map(|row| (row.get(0), row.get(1), row.get(2)))
                .collect::<Vec<_>>()
        });
        rows.sort();

        rows
    }

    /// Returns the encoded resource location, the metadata key and the encoded value of every row of `metadata_v2`,
    /// sorted.
    fn location_rows(&self) -> Vec<(Vec<u8>, String, Vec<u8>)> {
        let statement = format!(
            "SELECT resource_location, metadata_key, metadata_value FROM {}.metadata_v2",
            self.name
        );
        let mut rows = common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .query(&statement, &[])
                .expect("failed to read the locations")
                .into_iter()
                .map(|row| (row.get(0), row.get(1), row.get(2)))
                .collect::<Vec<_>>()
        });
        rows.sort();

        rows
    }

    /// Returns the resource URI and the encoded value of every row of the metadata table with the metadata key `key`,
    /// sorted.
    fn rows_of_key(&self, key: &str) -> Vec<(String, Vec<u8>)> {
        let statement = format!(
            "SELECT resource_uri, metadata_value FROM {}.metadata WHERE metadata_key = $1 ORDER BY 1",
            self.name
        );
        let key = key.to_owned();
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .query(&statement, &[&key])
                .expect("failed to read the rows")
                .into_iter()
                .map(|row| (row.get(0), row.get(1)))
                .collect()
        })
    }

    /// Returns the resource URI, the encoded value and the etag of every row of the metadata table with the metadata
    /// key `key`, sorted.
    fn rows_of_key_with_etags(&self, key: &str) -> Vec<(String, Vec<u8>, String)> {
        let statement = format!(
            "SELECT resource_uri, metadata_value, etag FROM {}.metadata WHERE metadata_key = $1 ORDER BY 1",
            self.name
        );
        let key = key.to_owned();
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .query(&statement, &[&key])
                .expect("failed to read the rows")
                .into_iter()
                .map(|row| (row.get(0), row.get(1), row.get(2)))
                .collect()
        })
    }

    /// Runs `statements`, with `{schema}` replaced by the name of the schema.
    fn execute_batch(&self, statements: &str) {
        let statements = statements.replace("{schema}", &self.name);
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .batch_execute(&statements)
                .expect("failed to execute the statements")
        });
    }

    /// Waits until `query` returns a single `1`.
    fn wait_until(&self, query: &str) {
        use std::time::Instant;

        let deadline = Instant::now() + Duration::from_secs(30);
        while self.query_strings(query) != ["1"] {
            assert!(Instant::now() < deadline, "timed out waiting for {query}");
            std::thread::sleep(Duration::from_millis(100));
        }
    }

    /// Runs a query whose rows hold a single text column.
    fn query_strings(&self, query: &str) -> Vec<String> {
        let query = query.to_owned();
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .query(&query, &[])
                .expect("failed to run the query")
                .into_iter()
                .map(|row| row.get(0))
                .collect()
        })
    }
}

impl Drop for Schema {
    fn drop(&mut self) {
        if !self.temporary || std::thread::panicking() {
            return;
        }

        let statement = format!("DROP SCHEMA {} CASCADE", self.name);
        common::env::get_env()
            .unwrap_postgres()
            .with_client(move |client| client.batch_execute(&statement).expect("failed to drop the schema"));
    }
}

/// The rows of `fixtures/metadata_release_1_2_5/rows.json`.
#[derive(Debug, serde::Deserialize)]
struct Release125Fixture {
    endpoint: String,
    stored: Vec<Release125Entry>,
    rejected: Vec<Release125Entry>,
}

impl Release125Fixture {
    fn load() -> Self {
        serde_json::from_str(include_str!("fixtures/metadata_release_1_2_5/rows.json"))
            .expect("failed to parse the fixture")
    }

    /// Creates the tables of release 1.2.5 in `schema` and inserts the stored rows, with the resource URI hash that this
    /// release computes.
    fn seed(&self, schema: &Schema) {
        use storage_service::backend::metadata::utils::Digest;

        let tables = format!(
            "BEGIN; SET LOCAL search_path TO {}; {} COMMIT;",
            schema.name,
            include_str!("fixtures/metadata_release_1_2_5/schema.sql")
        );
        let statement = format!(
            "INSERT INTO {}.metadata(resource_uri_hash, resource_uri, namespace, metadata_key, metadata_value, etag) \
                VALUES ($1, $2, $3, $4, $5, $6)",
            schema.name
        );
        let rows = self
            .stored
            .iter()
            .map(|entry| {
                let row = entry.row();

                (
                    Digest::compute(&row.resource_uri).to_digest_byte_string().to_vec(),
                    row.resource_uri.clone(),
                    row.namespace.clone(),
                    row.metadata_key.clone(),
                    from_hex(&row.metadata_value),
                    row.etag.clone(),
                )
            })
            .collect::<Vec<_>>();
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .batch_execute(&tables)
                .expect("failed to create the tables of release 1.2.5");
            for (hash, uri, namespace, key, value, etag) in &rows {
                client
                    .execute(&statement, &[hash, uri, namespace, key, value, etag])
                    .expect("failed to insert a row of release 1.2.5");
            }
        });
    }

    /// Starts a service with the endpoint of the fixture, whose metadata backend keeps its tables in `schema`.
    fn start_service(&self, schema: &Schema) -> Service {
        Service::builder()
            .with_s3_config(serde_json::json!({
                "endpoints": {
                    &self.endpoint: {
                        "region": "us-west-2",
                        "addressing_style": "path",
                        "metadata_backend": "default",
                        "permissions_enabled": false,
                        "credentials": { "anonymous": true },
                    },
                },
            }))
            .enable_url_normalization()
            .enable_postgres_metadata_in_schema(&schema.name)
            .start()
    }

    /// The stored entries whose rows this release reads.
    fn entries_read_by_this_release(&self) -> Vec<&Release125Entry> {
        self.stored
            .iter()
            .filter(|entry| entry.is_read_by_this_release())
            .collect()
    }

    /// The stored entries whose rows this release does not read.
    fn entries_missed_by_this_release(&self) -> Vec<&Release125Entry> {
        self.stored
            .iter()
            .filter(|entry| !entry.is_read_by_this_release())
            .collect()
    }

    /// The case and the value and the etag of the row of each of `entries`.
    fn stored_values_of<'a>(&self, entries: &[&'a Release125Entry]) -> Vec<(&'a str, Option<(Value, String)>)> {
        entries
            .iter()
            .map(|entry| (entry.case.as_str(), Some(entry.row().value_and_etag())))
            .collect()
    }

    /// The value and the etag of the row of the stored entry of `case`.
    fn stored_value_of(&self, case: &str) -> (Value, String) {
        self.stored
            .iter()
            .find(|entry| entry.case == case)
            .expect("the case is missing")
            .row()
            .value_and_etag()
    }

    /// The case and the resource URI hash of the row of each stored entry, as release 1.2.5 computed it.
    fn stored_resource_uri_hashes(&self) -> Vec<(&str, String)> {
        self.stored
            .iter()
            .map(|entry| (entry.case.as_str(), entry.row().resource_uri_hash.clone()))
            .collect()
    }

    /// The case and the resource URI hash of the row of each stored entry, as this release computes it.
    fn computed_resource_uri_hashes(&self) -> Vec<(&str, String)> {
        use storage_service::backend::metadata::utils::Digest;

        self.stored
            .iter()
            .map(|entry| {
                (
                    entry.case.as_str(),
                    to_hex(&Digest::compute(&entry.row().resource_uri).to_digest_byte_string()),
                )
            })
            .collect()
    }

    /// The case and the rejection of each rejected entry, as release 1.2.5 rejected it.
    fn expected_rejections(&self) -> Vec<(&str, Release125Write)> {
        self.rejected
            .iter()
            .map(|entry| (entry.case.as_str(), entry.expected_rejection()))
            .collect()
    }
}

#[derive(Debug, serde::Deserialize)]
struct Release125Entry {
    case: String,
    api: Release125Api,
    location: Release125Location,
    request_uri: String,
    namespace: Option<String>,
    #[serde(default)]
    etag_decoded_by_release: bool,
    #[serde(default)]
    plus_decoded_by_release: bool,
    #[serde(default)]
    metadata_key: String,
    row: Option<Release125Row>,
    error: Option<Release125Error>,
}

impl Release125Entry {
    fn row(&self) -> &Release125Row {
        self.row.as_ref().expect("the row is missing")
    }

    /// Whether this release reads the row of the entry: it does not read the rows whose resource etag has `%26` or
    /// `%3D`, which release 1.2.5 stored decoded, nor the rows whose resource etag has a literal `+`, which release 1.2.5
    /// stored as a space, nor the rows that release 1.2.5 wrote through a resource address with a version-id under the
    /// plain address.
    fn is_read_by_this_release(&self) -> bool {
        !self.etag_decoded_by_release
            && !self.plus_decoded_by_release
            && !RELEASE_1_2_5_VERSIONED_ADDRESSES.contains(&self.case.as_str())
    }

    fn expected_rejection(&self) -> Release125Write {
        let error = self.error.as_ref().expect("the error is missing");
        assert_eq!(error.code, "invalid_argument", "{}", self.case);

        match self.api {
            Release125Api::V1alphaGrpcSingle => {
                Release125Write::RequestRejected(tonic::Code::InvalidArgument, error.message.clone())
            },
            _ => Release125Write::EntryRejected("invalid_argument", error.message.clone()),
        }
    }

    /// Returns the versioned address, the plain address and the resource etag of the content of a v1beta resource
    /// identity of the entry with a version-id and a strong entity tag.
    fn content_of_version_identity(&self) -> Option<(String, String, String)> {
        let Release125Location::ResourceIdentity = self.location else {
            return None;
        };
        let (address, query) = self.request_uri.split_once('?')?;
        let query = query.split_once('#').map_or(query, |(query, _)| query);
        let parameter = |name: &str| {
            query
                .split('&')
                .find_map(|parameter| parameter.strip_prefix(name)?.strip_prefix('='))
        };
        let version_id = parameter("version-id")?;
        let etag = percent_encoding::percent_decode_str(parameter("etag")?)
            .decode_utf8()
            .ok()?
            .into_owned();
        if etag.len() < 2 || !etag.starts_with('"') || !etag.ends_with('"') || etag[1..etag.len() - 1].contains('"') {
            return None;
        }

        Some((format!("{address}?version-id={version_id}"), address.to_owned(), etag))
    }
}

#[derive(Debug, Clone, Copy, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
enum Release125Api {
    V1betaGrpcBatch,
    V1betaRestBatch,
    V1alphaGrpcBatch,
    V1alphaGrpcSingle,
}

#[derive(Debug, Clone, Copy, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
enum Release125Location {
    ResourceIdentity,
    ResourceAddress,
    FolderAddress,
    Uri,
}

#[derive(Debug, serde::Deserialize)]
struct Release125Row {
    resource_uri: String,
    resource_uri_hash: String,
    namespace: String,
    metadata_key: String,
    metadata_value: String,
    etag: String,
}

impl Release125Row {
    fn value_and_etag(&self) -> (Value, String) {
        use storage_service::backend::metadata::utils::decode_value;

        (
            decode_value(&from_hex(&self.metadata_value)).expect("value is invalid"),
            self.etag.clone(),
        )
    }
}

#[derive(Debug, serde::Deserialize)]
struct Release125Error {
    code: String,
    message: String,
}

#[derive(Debug, PartialEq)]
enum Release125Write {
    Written,
    EntryRejected(&'static str, String),
    RequestRejected(tonic::Code, String),
}

struct Release125Clients {
    v1alpha: crate::common::clients::metadata::v1alpha::Client,
    v1beta: crate::common::clients::metadata::v1beta::Client,
    v1beta_rest: crate::common::clients::metadata::v1beta::Client,
    v1beta2: Client,
}

impl Release125Clients {
    async fn connect(service: &Service) -> Self {
        Self {
            v1alpha: service.metadata_v1alpha_client(Interface::Grpc).await,
            v1beta: service.metadata_v1beta_client(Interface::Grpc).await,
            v1beta_rest: service.metadata_v1beta_client(Interface::Rest).await,
            v1beta2: service.metadata_v1beta2_client(Interface::Grpc).await,
        }
    }

    /// Reads the key of the row of each of `entries` as [`Self::read`] does, with the case of each.
    async fn read_each<'a>(&self, entries: &[&'a Release125Entry]) -> Vec<(&'a str, Option<(Value, String)>)> {
        let mut reads = Vec::new();
        for entry in entries {
            reads.push((entry.case.as_str(), self.read(entry).await));
        }

        reads
    }

    /// Reads the key of the row of each of `entries` that is a v1beta resource identity with a version-id through the
    /// content at its versioned and its plain address, with the case of each.
    async fn read_content_of_each_version_identity<'a>(
        &self,
        entries: &[&'a Release125Entry],
    ) -> Vec<(&'a str, Option<(Value, String)>, Option<(Value, String)>)> {
        let mut reads = Vec::new();
        for entry in entries {
            if let Some((versioned, plain, etag)) = entry.content_of_version_identity() {
                reads.push((
                    entry.case.as_str(),
                    self.read_content(versioned, &etag, entry).await,
                    self.read_content(plain, &etag, entry).await,
                ));
            }
        }

        reads
    }

    /// Sends the write of each of `entries` as [`Self::write`] does, with the case of each.
    async fn write_each<'a>(&self, entries: &'a [Release125Entry]) -> Vec<(&'a str, Release125Write)> {
        let mut writes = Vec::new();
        for entry in entries {
            writes.push((entry.case.as_str(), self.write(entry).await));
        }

        writes
    }

    /// Reads the key of the row of `entry` through the API and the location of the request that wrote it, as the value
    /// and the etag.
    async fn read(&self, entry: &Release125Entry) -> Option<(Value, String)> {
        use crate::common::clients::metadata::types::{
            v1alpha::{self, ResourceLocationExt as _},
            v1beta::{self, ResourceLocationExt as _},
        };

        let row = entry.row();
        match entry.api {
            Release125Api::V1betaGrpcBatch | Release125Api::V1betaRestBatch => {
                use v1beta::{
                    batch_error_entry::Code, get_metadata_batch_response_entry::Outcome, GetMetadataBatchRequest,
                    GetMetadataBatchRequestEntry, ResourceLocation,
                };

                let client = match entry.api {
                    Release125Api::V1betaRestBatch => &self.v1beta_rest,
                    _ => &self.v1beta,
                };
                let location = match entry.location {
                    Release125Location::ResourceIdentity => ResourceLocation::resource_identity(&entry.request_uri),
                    Release125Location::ResourceAddress => ResourceLocation::resource_address(&entry.request_uri),
                    Release125Location::FolderAddress => ResourceLocation::folder_address(&entry.request_uri),
                    Release125Location::Uri => panic!("unexpected location of {}", entry.case),
                };
                let response = client
                    .get_metadata_batch_sorted(GetMetadataBatchRequest {
                        requests: vec![GetMetadataBatchRequestEntry {
                            resource_location: Some(location),
                            user_metadata_key: row.metadata_key.clone(),
                            namespace: entry.namespace.clone(),
                        }],
                    })
                    .await
                    .expect("get metadata batch failed");

                match response.results.into_iter().next().and_then(|entry| entry.outcome) {
                    Some(Outcome::Success(value)) => Some((value.value.expect("value is missing"), value.etag)),
                    Some(Outcome::Error(error)) if error.code == Code::NotFound as i32 => None,
                    other => panic!("unexpected outcome {other:?}"),
                }
            },
            Release125Api::V1alphaGrpcBatch => {
                use v1alpha::{
                    batch_error_entry::Code, get_metadata_batch_response_entry::Outcome, GetMetadataBatchRequest,
                    GetMetadataBatchRequestEntry, ResourceLocation,
                };

                let location = match entry.location {
                    Release125Location::ResourceIdentity => ResourceLocation::resource_identity(&entry.request_uri),
                    Release125Location::ResourceAddress => ResourceLocation::resource_address(&entry.request_uri),
                    Release125Location::FolderAddress => ResourceLocation::folder_address(&entry.request_uri),
                    Release125Location::Uri => panic!("unexpected location of {}", entry.case),
                };
                let response = self
                    .v1alpha
                    .get_metadata_batch_sorted(GetMetadataBatchRequest {
                        requests: vec![GetMetadataBatchRequestEntry {
                            resource_location: Some(location),
                            user_metadata_key: row.metadata_key.clone(),
                            namespace: entry.namespace.clone(),
                        }],
                    })
                    .await
                    .expect("get metadata batch failed");

                match response.results.into_iter().next().and_then(|entry| entry.outcome) {
                    Some(Outcome::Success(value)) => Some((value.value.expect("value is missing"), value.etag)),
                    Some(Outcome::Error(error)) if error.code == Code::NotFound as i32 => None,
                    other => panic!("unexpected outcome {other:?}"),
                }
            },
            Release125Api::V1alphaGrpcSingle => {
                use v1alpha::GetMetadataRequest;

                let mut response = self
                    .v1alpha
                    .get_metadata(GetMetadataRequest {
                        uri: entry.request_uri.clone(),
                        user_metadata_keys: vec![row.metadata_key.clone()],
                    })
                    .await
                    .expect("get metadata failed");

                response
                    .user_metadata
                    .remove(&row.metadata_key)
                    .map(|value| (value.value.expect("value is missing"), value.etag))
            },
        }
    }

    /// Reads the key of the row of `entry` through the v1beta2 content at `address` with `etag`.
    async fn read_content(&self, address: String, etag: &str, entry: &Release125Entry) -> Option<(Value, String)> {
        use crate::common::clients::metadata::types::v1beta2::{
            batch_error_entry::Code, get_metadata_batch_response_entry::Outcome, GetMetadataBatchRequest,
            GetMetadataBatchRequestEntry,
        };

        let row = entry.row();
        let response = self
            .v1beta2
            .get_metadata_batch_sorted(GetMetadataBatchRequest {
                requests: vec![GetMetadataBatchRequestEntry {
                    resource_location: Some(ResourceLocation::content_at_resource_address(address, etag)),
                    user_metadata_key: row.metadata_key.clone(),
                    namespace: entry.namespace.clone(),
                }],
            })
            .await
            .expect("get metadata batch failed");

        match response.results.into_iter().next().and_then(|entry| entry.outcome) {
            Some(Outcome::Success(value)) => Some((value.value.expect("value is missing"), value.etag)),
            Some(Outcome::Error(error)) if error.code == Code::NotFound as i32 => None,
            other => panic!("unexpected outcome {other:?}"),
        }
    }

    /// Sends the write of `entry` through the API and the location of its request.
    async fn write(&self, entry: &Release125Entry) -> Release125Write {
        use crate::common::clients::metadata::types::{
            v1alpha::{self, ResourceLocationExt as _},
            v1beta::{self, ResourceLocationExt as _},
        };

        let value = Some(string_value(format!("s-{}", entry.case)));
        match (entry.api, entry.location) {
            (Release125Api::V1betaGrpcBatch, Release125Location::ResourceIdentity) => {
                use v1beta::{
                    update_metadata_batch_response_entry::Outcome, ResourceLocation, UpdateMetadataBatchRequest,
                    UpdateMetadataBatchRequestEntry,
                };

                let response = self
                    .v1beta
                    .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
                        requests: vec![UpdateMetadataBatchRequestEntry {
                            resource_location: Some(ResourceLocation::resource_identity(&entry.request_uri)),
                            user_metadata_key: entry.metadata_key.clone(),
                            user_metadata: value,
                            expected_etag: None,
                            namespace: entry.namespace.clone(),
                        }],
                    })
                    .await;

                match response.map(|response| response.results.into_iter().next().and_then(|entry| entry.outcome)) {
                    Ok(Some(Outcome::Success(_))) => Release125Write::Written,
                    Ok(Some(Outcome::Error(error))) => Release125Write::EntryRejected(
                        v1beta::batch_error_entry::Code::try_from(error.code)
                            .map(|code| code.as_str_name())
                            .map(release_1_2_5_code_name)
                            .unwrap_or("unknown"),
                        error.message,
                    ),
                    Ok(None) => panic!("outcome is missing"),
                    Err(status) => Release125Write::RequestRejected(status.code(), status.message().to_owned()),
                }
            },
            (Release125Api::V1alphaGrpcBatch, Release125Location::ResourceIdentity) => {
                use v1alpha::{
                    update_metadata_batch_response_entry::Outcome, ResourceLocation, UpdateMetadataBatchRequest,
                    UpdateMetadataBatchRequestEntry,
                };

                let response = self
                    .v1alpha
                    .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
                        requests: vec![UpdateMetadataBatchRequestEntry {
                            resource_location: Some(ResourceLocation::resource_identity(&entry.request_uri)),
                            user_metadata_key: entry.metadata_key.clone(),
                            user_metadata: value,
                            expected_etag: None,
                            namespace: entry.namespace.clone(),
                        }],
                    })
                    .await;

                match response.map(|response| response.results.into_iter().next().and_then(|entry| entry.outcome)) {
                    Ok(Some(Outcome::Success(_))) => Release125Write::Written,
                    Ok(Some(Outcome::Error(error))) => Release125Write::EntryRejected(
                        v1alpha::batch_error_entry::Code::try_from(error.code)
                            .map(|code| code.as_str_name())
                            .map(release_1_2_5_code_name)
                            .unwrap_or("unknown"),
                        error.message,
                    ),
                    Ok(None) => panic!("outcome is missing"),
                    Err(status) => Release125Write::RequestRejected(status.code(), status.message().to_owned()),
                }
            },
            (Release125Api::V1alphaGrpcSingle, Release125Location::Uri) => {
                use v1alpha::UpdateMetadataRequest;

                let response = self
                    .v1alpha
                    .update_metadata(UpdateMetadataRequest {
                        uri: entry.request_uri.clone(),
                        user_metadata_key: entry.metadata_key.clone(),
                        user_metadata: value,
                        expected_etag: None,
                    })
                    .await;

                match response {
                    Ok(_) => Release125Write::Written,
                    Err(status) => Release125Write::RequestRejected(status.code(), status.message().to_owned()),
                }
            },
            other => panic!("unexpected request {other:?} of {}", entry.case),
        }
    }
}

/// Where a conditional write or delete finds the value of the key `key` of its location.
#[derive(Clone, Copy)]
enum Stored {
    /// The content at a resource address, whose key has only the row of release 1.2.5 of its resource URI.
    ContentInARowOfRelease125,
    /// The content at a resource address, whose key has a row of its own.
    Content,
    /// A versioned resource address, which has no resource URI, whose key has a row of its own.
    VersionedAddress,
}

impl Stored {
    /// Returns the location of the value at the path `address`.
    fn location(self, address: &str) -> ResourceLocation {
        match self {
            Self::ContentInARowOfRelease125 | Self::Content => {
                ResourceLocation::content_at_resource_address(address, ETAG)
            },
            Self::VersionedAddress => ResourceLocation::resource_address(format!("{address}?version-id=v1")),
        }
    }

    /// Stores the value `stored` of the key `key` at the path `address` and returns its location and the etag that a
    /// read of it returns.
    async fn store(self, client: &Client, address: &str) -> (ResourceLocation, String) {
        let location = self.location(address);
        let etag = match self {
            Self::ContentInARowOfRelease125 => {
                Schema::shared().write_as_release_1_2_5(&format!("{address}?etag={ENCODED_ETAG}"), "key", "stored")
            },
            Self::Content | Self::VersionedAddress => write(client, location.clone(), "key", "stored", None)
                .await
                .expect("write failed"),
        };

        (location, etag)
    }
}

fn random_address(service: &Service) -> String {
    service
        .s3_url_builder()
        .path(get_random_alphanumeric_string(16))
        .to_string()
}

/// Returns the encoded resource location of `tag` and `components`: `0` for a resource address, `1` for the content at
/// a resource address and `2` for a folder address, each component prefixed with its length as a 32-bit little-endian
/// integer.
fn encoded_location(tag: u8, components: &[&str]) -> Vec<u8> {
    components.iter().fold(vec![tag], |mut location, component| {
        location.extend_from_slice(&(component.len() as u32).to_le_bytes());
        location.extend_from_slice(component.as_bytes());

        location
    })
}

fn string_value(value: impl Into<String>) -> Value {
    Value {
        kind: Some(Kind::StringValue(value.into())),
    }
}

fn string_of(value: Value) -> String {
    match value.kind {
        Some(Kind::StringValue(value)) => value,
        other => panic!("unexpected value {other:?}"),
    }
}

fn encoded(value: &str) -> Vec<u8> {
    use storage_service::backend::metadata::utils::encode_value;

    encode_value(&string_value(value)).expect("value is invalid").to_vec()
}

fn failed_precondition_code() -> i32 {
    use crate::common::clients::metadata::types::v1beta2::batch_error_entry::Code;

    Code::FailedPrecondition as i32
}

/// An entry that writes `value` to the key `key` of `location`.
fn update_entry(
    location: ResourceLocation,
    value: &str,
) -> crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequestEntry {
    crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequestEntry {
        resource_location: Some(location),
        user_metadata_key: "key".into(),
        user_metadata: Some(string_value(value)),
        expected_etag: None,
        namespace: None,
    }
}

/// An entry that writes the name of the key `key` to it at `location`.
fn update_entry_of_key(
    location: ResourceLocation,
    key: &str,
) -> crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequestEntry {
    crate::common::clients::metadata::types::v1beta2::UpdateMetadataBatchRequestEntry {
        user_metadata_key: key.into(),
        ..update_entry(location, key)
    }
}

/// Writes `value` to `key` of `location` and returns the new etag, or the error code of the entry.
async fn write(
    client: &Client,
    location: ResourceLocation,
    key: &str,
    value: &str,
    expected_etag: Option<String>,
) -> Result<String, i32> {
    use crate::common::clients::metadata::types::v1beta2::{
        update_metadata_batch_response_entry::Outcome, UpdateMetadataBatchRequest, UpdateMetadataBatchRequestEntry,
    };

    let response = client
        .update_metadata_batch_sorted(UpdateMetadataBatchRequest {
            requests: vec![UpdateMetadataBatchRequestEntry {
                resource_location: Some(location),
                user_metadata_key: key.into(),
                user_metadata: Some(string_value(value)),
                expected_etag,
                namespace: None,
            }],
        })
        .await
        .expect("update metadata batch failed");

    match response.results.into_iter().next().and_then(|entry| entry.outcome) {
        Some(Outcome::Success(success)) => Ok(success.etag),
        Some(Outcome::Error(error)) => Err(error.code),
        None => panic!("outcome is missing"),
    }
}

/// Deletes `key` of `location`, returning the error code of the entry if it fails.
async fn delete(
    client: &Client,
    location: ResourceLocation,
    key: &str,
    expected_etag: Option<String>,
) -> Result<(), i32> {
    use crate::common::clients::metadata::types::v1beta2::{
        delete_metadata_batch_response_entry::Outcome, DeleteMetadataBatchRequest, DeleteMetadataBatchRequestEntry,
    };

    let response = client
        .delete_metadata_batch_sorted(DeleteMetadataBatchRequest {
            requests: vec![DeleteMetadataBatchRequestEntry {
                resource_location: Some(location),
                user_metadata_key: key.into(),
                expected_etag,
                namespace: None,
            }],
        })
        .await
        .expect("delete metadata batch failed");

    match response.results.into_iter().next().and_then(|entry| entry.outcome) {
        Some(Outcome::Success(_)) => Ok(()),
        Some(Outcome::Error(error)) => Err(error.code),
        None => panic!("outcome is missing"),
    }
}

/// Reads `key` of `location` as its value and etag, `None` if it is not found.
async fn read_value(client: &Client, location: ResourceLocation, key: &str) -> Option<(String, String)> {
    use crate::common::clients::metadata::types::v1beta2::{
        batch_error_entry::Code, get_metadata_batch_response_entry::Outcome, GetMetadataBatchRequest,
        GetMetadataBatchRequestEntry,
    };

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![GetMetadataBatchRequestEntry {
                resource_location: Some(location),
                user_metadata_key: key.into(),
                namespace: None,
            }],
        })
        .await
        .expect("get metadata batch failed");

    match response.results.into_iter().next().and_then(|entry| entry.outcome) {
        Some(Outcome::Success(value)) => Some((string_of(value.value.expect("value is missing")), value.etag)),
        Some(Outcome::Error(error)) if error.code == Code::NotFound as i32 => None,
        other => panic!("unexpected outcome {other:?}"),
    }
}

async fn read_v1beta(
    client: &crate::common::clients::metadata::v1beta::Client,
    location: crate::common::clients::metadata::types::v1beta::ResourceLocation,
) -> Option<(String, String)> {
    use crate::common::clients::metadata::types::v1beta::{
        batch_error_entry::Code, get_metadata_batch_response_entry::Outcome, GetMetadataBatchRequest,
        GetMetadataBatchRequestEntry,
    };

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![GetMetadataBatchRequestEntry {
                resource_location: Some(location),
                user_metadata_key: "key".into(),
                namespace: None,
            }],
        })
        .await
        .expect("get metadata batch failed");

    match response.results.into_iter().next().and_then(|entry| entry.outcome) {
        Some(Outcome::Success(value)) => Some((string_of(value.value.expect("value is missing")), value.etag)),
        Some(Outcome::Error(error)) if error.code == Code::NotFound as i32 => None,
        other => panic!("unexpected outcome {other:?}"),
    }
}

async fn read_v1alpha(
    client: &crate::common::clients::metadata::v1alpha::Client,
    location: crate::common::clients::metadata::types::v1alpha::ResourceLocation,
) -> Option<(String, String)> {
    use crate::common::clients::metadata::types::v1alpha::{
        batch_error_entry::Code, get_metadata_batch_response_entry::Outcome, GetMetadataBatchRequest,
        GetMetadataBatchRequestEntry,
    };

    let response = client
        .get_metadata_batch_sorted(GetMetadataBatchRequest {
            requests: vec![GetMetadataBatchRequestEntry {
                resource_location: Some(location),
                user_metadata_key: "key".into(),
                namespace: None,
            }],
        })
        .await
        .expect("get metadata batch failed");

    match response.results.into_iter().next().and_then(|entry| entry.outcome) {
        Some(Outcome::Success(value)) => Some((string_of(value.value.expect("value is missing")), value.etag)),
        Some(Outcome::Error(error)) if error.code == Code::NotFound as i32 => None,
        other => panic!("unexpected outcome {other:?}"),
    }
}

/// Lists the keys and values of `location`.
async fn list(client: &Client, location: ResourceLocation) -> Vec<(String, String)> {
    use crate::common::clients::metadata::types::v1beta2::QueryMetadataRequest;

    client
        .query_metadata_sorted(QueryMetadataRequest {
            resource_location: Some(location),
            namespace: None,
        })
        .await
        .expect("query metadata failed")
        .results
        .into_iter()
        .map(|entry| {
            let value = entry
                .user_metadata
                .and_then(|value| value.value)
                .expect("value is missing");

            (entry.user_metadata_key, string_of(value))
        })
        .collect()
}

fn release_1_2_5_code_name(name: &str) -> &'static str {
    match name {
        "CODE_INVALID_ARGUMENT" => "invalid_argument",
        "CODE_NOT_FOUND" => "not_found",
        _ => "other",
    }
}

fn to_hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn from_hex(value: &str) -> Vec<u8> {
    (0..value.len())
        .step_by(2)
        .map(|index| u8::from_str_radix(&value[index..index + 2], 16).expect("invalid hex"))
        .collect()
}

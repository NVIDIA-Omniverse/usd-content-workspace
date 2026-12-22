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

pub mod codec;

pub mod google {
    pub mod protobuf {
        tonic::include_proto!("event-publisher-v1beta/google.protobuf");
    }
}

pub mod nvidia {
    pub mod omniverse {
        pub mod discovery {
            pub mod capabilities {
                pub mod v2alpha {
                    pub const FILE_DESCRIPTOR_SET: &[u8] =
                        tonic::include_file_descriptor_set!("discovery-capabilities-v2alpha/v2alpha");
                    tonic::include_proto!(
                        "discovery-capabilities-v2alpha/nvidia.omniverse.discovery.capabilities.v2alpha"
                    );
                }
            }
        }
        pub mod permission {
            pub mod v1beta {
                tonic::include_proto!("permissions-v1beta/nvidia.omniverse.permission.v1beta");
            }
        }
        pub mod storage {
            pub use storage_core_protos::nvidia::omniverse::storage::filefolder;
            pub use storage_core_protos::nvidia::omniverse::storage::fileobject;

            pub mod metadata {

                pub mod v1alpha {
                    pub const FILE_DESCRIPTOR_SET: &[u8] =
                        tonic::include_file_descriptor_set!("metadata-v1alpha/v1alpha");
                    tonic::include_proto!("metadata-v1alpha/nvidia.omniverse.storage.metadata.v1alpha");
                }

                pub mod v1testmetadata {
                    pub const FILE_DESCRIPTOR_SET: &[u8] =
                        tonic::include_file_descriptor_set!("metadata-v1testmetadata/v1testmetadata");
                    tonic::include_proto!("metadata-v1testmetadata/nvidia.omniverse.storage.metadata.v1testmetadata");
                }
            }
        }
        pub mod notifications {
            pub mod publisher {
                pub mod v1beta {
                    pub const FILE_DESCRIPTOR_SET: &[u8] =
                        tonic::include_file_descriptor_set!("event-publisher-v1beta/v1beta");
                    tonic::include_proto!("event-publisher-v1beta/nvidia.omniverse.notifications.publisher.v1beta");
                }
            }
        }
        pub mod metadata {
            pub mod v1beta {
                pub const FILE_DESCRIPTOR_SET: &[u8] =
                    tonic::include_file_descriptor_set!("metadata-api-v1beta/v1beta");
                tonic::include_proto!("metadata-api-v1beta/nvidia.omniverse.metadata.v1beta");
            }
            pub mod v1beta2 {
                // The doc comments are generated verbatim from the vendored proto, whose
                // wrapped list items are valid proto comments but not rustdoc-indented.
                #![allow(clippy::doc_lazy_continuation)]
                pub const FILE_DESCRIPTOR_SET: &[u8] =
                    tonic::include_file_descriptor_set!("metadata-api-v1beta2/v1beta2");
                tonic::include_proto!("metadata-api-v1beta2/nvidia.omniverse.metadata.v1beta2");
            }
        }
    }
}

use serde::{
    de::{Deserializer, IgnoredAny},
    ser::{Error, Serializer},
    Deserialize, Serialize,
};
use utoipa::{PartialSchema, ToSchema};

use std::collections::{BTreeMap, HashMap};

impl Serialize for crate::google::protobuf::Value {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        use crate::google::protobuf::value::Kind;
        match &self.kind {
            Some(Kind::NullValue(_)) => serializer.serialize_none(),
            Some(Kind::NumberValue(n)) => serializer.serialize_f64(*n),
            Some(Kind::StringValue(s)) => serializer.serialize_str(s),
            Some(Kind::BoolValue(b)) => serializer.serialize_bool(*b),
            Some(Kind::StructValue(s)) => s.serialize(serializer),
            Some(Kind::ListValue(l)) => l.serialize(serializer),
            None => serializer.serialize_none(),
        }
    }
}

impl<'de> Deserialize<'de> for crate::google::protobuf::Value {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        use crate::google::protobuf::value::Kind;
        use serde::de::Error;

        struct ValueVisitor;

        impl<'de> serde::de::Visitor<'de> for ValueVisitor {
            type Value = crate::google::protobuf::Value;

            fn expecting(&self, formatter: &mut std::fmt::Formatter) -> std::fmt::Result {
                formatter.write_str("a valid JSON value")
            }

            fn visit_bool<E>(self, v: bool) -> Result<Self::Value, E>
            where
                E: Error,
            {
                Ok(crate::google::protobuf::Value {
                    kind: Some(Kind::BoolValue(v)),
                })
            }

            fn visit_i64<E>(self, v: i64) -> Result<Self::Value, E>
            where
                E: Error,
            {
                Ok(crate::google::protobuf::Value {
                    kind: Some(Kind::NumberValue(v as f64)),
                })
            }

            fn visit_u64<E>(self, v: u64) -> Result<Self::Value, E>
            where
                E: Error,
            {
                Ok(crate::google::protobuf::Value {
                    kind: Some(Kind::NumberValue(v as f64)),
                })
            }

            fn visit_f64<E>(self, v: f64) -> Result<Self::Value, E>
            where
                E: Error,
            {
                Ok(crate::google::protobuf::Value {
                    kind: Some(Kind::NumberValue(v)),
                })
            }

            fn visit_str<E>(self, v: &str) -> Result<Self::Value, E>
            where
                E: Error,
            {
                Ok(crate::google::protobuf::Value {
                    kind: Some(Kind::StringValue(v.to_owned())),
                })
            }

            fn visit_none<E>(self) -> Result<Self::Value, E>
            where
                E: Error,
            {
                Ok(crate::google::protobuf::Value {
                    kind: Some(Kind::NullValue(0)), // 0 is the default enum value for NullValue
                })
            }

            fn visit_some<D>(self, deserializer: D) -> Result<Self::Value, D::Error>
            where
                D: Deserializer<'de>,
            {
                Deserialize::deserialize(deserializer)
            }

            fn visit_seq<A>(self, seq: A) -> Result<Self::Value, A::Error>
            where
                A: serde::de::SeqAccess<'de>,
            {
                let list =
                    crate::google::protobuf::ListValue::deserialize(serde::de::value::SeqAccessDeserializer::new(seq))?;
                Ok(crate::google::protobuf::Value {
                    kind: Some(Kind::ListValue(list)),
                })
            }

            fn visit_map<A>(self, map: A) -> Result<Self::Value, A::Error>
            where
                A: serde::de::MapAccess<'de>,
            {
                let struct_value =
                    crate::google::protobuf::Struct::deserialize(serde::de::value::MapAccessDeserializer::new(map))?;
                Ok(crate::google::protobuf::Value {
                    kind: Some(Kind::StructValue(struct_value)),
                })
            }
        }

        deserializer.deserialize_any(ValueVisitor)
    }
}

impl Serialize for crate::google::protobuf::Struct {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        use serde::ser::SerializeMap;
        let mut map = serializer.serialize_map(Some(self.fields.len()))?;
        for (k, v) in &self.fields {
            map.serialize_entry(k, v)?;
        }
        map.end()
    }
}

impl<'de> Deserialize<'de> for crate::google::protobuf::Struct {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        let fields = HashMap::<String, crate::google::protobuf::Value>::deserialize(deserializer)?;
        Ok(Self { fields })
    }
}

impl Serialize for crate::google::protobuf::ListValue {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        use serde::ser::SerializeSeq;
        let mut seq = serializer.serialize_seq(Some(self.values.len()))?;
        for value in &self.values {
            seq.serialize_element(value)?;
        }
        seq.end()
    }
}

impl<'de> Deserialize<'de> for crate::google::protobuf::ListValue {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        let values = Vec::<crate::google::protobuf::Value>::deserialize(deserializer)?;
        Ok(Self { values })
    }
}

impl get_size2::GetSize for crate::google::protobuf::Value {
    fn get_heap_size(&self) -> usize {
        self.kind.get_heap_size()
    }
}

impl get_size2::GetSize for crate::google::protobuf::ListValue {
    fn get_heap_size(&self) -> usize {
        self.values.get_heap_size()
    }
}

impl get_size2::GetSize for crate::google::protobuf::Struct {
    fn get_heap_size(&self) -> usize {
        self.fields.get_heap_size()
    }
}

impl get_size2::GetSize for crate::google::protobuf::value::Kind {
    fn get_heap_size(&self) -> usize {
        match self {
            Self::ListValue(value) => value.get_heap_size(),
            Self::StructValue(value) => value.get_heap_size(),
            Self::StringValue(value) => value.get_heap_size(),
            _ => 0,
        }
    }
}

#[derive(Serialize, Deserialize, ToSchema)]
enum SerializableResourceLocation<T> {
    #[serde(rename = "resource_address")]
    ResourceAddress(T),
    #[serde(rename = "resource_identity")]
    ResourceIdentity(T),
    #[serde(rename = "folder_address")]
    FolderAddress(T),
}

#[derive(Serialize, ToSchema)]
enum SerializableResourceLocationV1beta2<'a> {
    #[serde(rename = "resource_address")]
    Resource(&'a str),
    #[serde(rename = "content_at_resource_address")]
    Content(#[schema(inline)] SerializableContentAtResourceAddressV1beta2<'a>),
    #[serde(rename = "folder_address")]
    Folder(&'a str),
}

#[derive(Serialize, ToSchema)]
#[serde(deny_unknown_fields)]
struct SerializableContentAtResourceAddressV1beta2<'a> {
    resource_address: &'a str,
    #[schema(max_length = 1024)]
    resource_etag: &'a str,
}

/// Reads a v1beta2 resource location. A location without exactly one valid member, for example one with a property
/// of an earlier shape, reads as an empty location, which the service rejects per batch entry rather than failing the
/// whole request or reading only the members that it knows.
#[derive(Deserialize)]
struct DeserializableResourceLocationV1beta2 {
    #[serde(default, deserialize_with = "deserialize_present")]
    resource_address: Option<Option<String>>,
    #[serde(default, deserialize_with = "deserialize_present")]
    content_at_resource_address: Option<Option<DeserializableContentAtResourceAddressV1beta2>>,
    #[serde(default, deserialize_with = "deserialize_present")]
    folder_address: Option<Option<String>>,
    #[serde(flatten)]
    unknown: BTreeMap<String, IgnoredAny>,
}

#[derive(Deserialize)]
struct DeserializableContentAtResourceAddressV1beta2 {
    #[serde(default)]
    resource_address: Option<String>,
    #[serde(default)]
    resource_etag: Option<String>,
    #[serde(flatten)]
    unknown: BTreeMap<String, IgnoredAny>,
}

impl Serialize for nvidia::omniverse::storage::metadata::v1alpha::ResourceLocation {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        use crate::{
            nvidia::omniverse::storage::metadata::v1alpha::resource_location::Resource, SerializableResourceLocation::*,
        };

        let wrapper = match self
            .resource
            .as_ref()
            .ok_or_else(|| S::Error::custom("resource cannot be null"))?
        {
            Resource::ResourceAddress(value) => ResourceAddress(value.as_str()),
            Resource::ResourceIdentity(value) => ResourceIdentity(value.encoded_identity.as_str()),
            Resource::FolderAddress(value) => FolderAddress(value.uri.as_str()),
        };

        wrapper.serialize(serializer)
    }
}

impl<'de> Deserialize<'de> for nvidia::omniverse::storage::metadata::v1alpha::ResourceLocation {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        use crate::nvidia::omniverse::storage::{
            filefolder::v1alpha::FolderAddress, fileobject::v1alpha::ResourceIdentity,
            metadata::v1alpha::resource_location::Resource,
        };

        let wrapper = SerializableResourceLocation::<String>::deserialize(deserializer)?;
        match wrapper {
            SerializableResourceLocation::ResourceAddress(value) => Ok(Self {
                resource: Some(Resource::ResourceAddress(value)),
            }),
            SerializableResourceLocation::ResourceIdentity(value) => Ok(Self {
                resource: Some(Resource::ResourceIdentity(ResourceIdentity {
                    encoded_identity: value,
                })),
            }),
            SerializableResourceLocation::FolderAddress(value) => Ok(Self {
                resource: Some(Resource::FolderAddress(FolderAddress { uri: value })),
            }),
        }
    }
}

impl PartialSchema for nvidia::omniverse::storage::metadata::v1alpha::ResourceLocation {
    fn schema() -> utoipa::openapi::RefOr<utoipa::openapi::schema::Schema> {
        SerializableResourceLocation::<String>::schema()
    }
}

impl ToSchema for nvidia::omniverse::storage::metadata::v1alpha::ResourceLocation {}

impl Serialize for nvidia::omniverse::metadata::v1beta::ResourceLocation {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        use crate::{
            nvidia::omniverse::metadata::v1beta::resource_location::Resource, SerializableResourceLocation::*,
        };

        let wrapper = match self
            .resource
            .as_ref()
            .ok_or_else(|| S::Error::custom("resource cannot be null"))?
        {
            Resource::ResourceAddress(value) => ResourceAddress(value.as_str()),
            Resource::ResourceIdentity(value) => ResourceIdentity(value.encoded_identity.as_str()),
            Resource::FolderAddress(value) => FolderAddress(value.uri.as_str()),
        };

        wrapper.serialize(serializer)
    }
}

impl<'de> Deserialize<'de> for nvidia::omniverse::metadata::v1beta::ResourceLocation {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        use crate::nvidia::omniverse::metadata::v1beta::{
            resource_location::Resource, FolderAddress, ResourceIdentity,
        };

        let wrapper = SerializableResourceLocation::<String>::deserialize(deserializer)?;
        match wrapper {
            SerializableResourceLocation::ResourceAddress(value) => Ok(Self {
                resource: Some(Resource::ResourceAddress(value)),
            }),
            SerializableResourceLocation::ResourceIdentity(value) => Ok(Self {
                resource: Some(Resource::ResourceIdentity(ResourceIdentity {
                    encoded_identity: value,
                })),
            }),
            SerializableResourceLocation::FolderAddress(value) => Ok(Self {
                resource: Some(Resource::FolderAddress(FolderAddress { uri: value })),
            }),
        }
    }
}

impl PartialSchema for nvidia::omniverse::metadata::v1beta::ResourceLocation {
    fn schema() -> utoipa::openapi::RefOr<utoipa::openapi::schema::Schema> {
        SerializableResourceLocation::<String>::schema()
    }
}

impl ToSchema for nvidia::omniverse::metadata::v1beta::ResourceLocation {}

impl Serialize for nvidia::omniverse::metadata::v1beta2::ResourceLocation {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        use crate::{
            nvidia::omniverse::metadata::v1beta2::resource_location::Location, SerializableResourceLocationV1beta2::*,
        };

        let wrapper = match self
            .location
            .as_ref()
            .ok_or_else(|| S::Error::custom("location cannot be null"))?
        {
            Location::ResourceAddress(value) => Resource(value.as_str()),
            Location::ContentAtResourceAddress(value) => Content(SerializableContentAtResourceAddressV1beta2 {
                resource_address: value.resource_address.as_str(),
                resource_etag: value.resource_etag.as_str(),
            }),
            Location::FolderAddress(value) => Folder(value.as_str()),
        };

        wrapper.serialize(serializer)
    }
}

impl<'de> Deserialize<'de> for nvidia::omniverse::metadata::v1beta2::ResourceLocation {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        use crate::nvidia::omniverse::metadata::v1beta2::{resource_location::Location, ContentAtResourceAddress};

        let wrapper = DeserializableResourceLocationV1beta2::deserialize(deserializer)?;
        if !wrapper.unknown.is_empty() {
            return Ok(Self { location: None });
        }

        let location = match (
            wrapper.resource_address,
            wrapper.content_at_resource_address,
            wrapper.folder_address,
        ) {
            (Some(Some(value)), None, None) => Some(Location::ResourceAddress(value)),
            // An omitted or null member reads as empty, as gRPC reads an omitted field, so that the service validates
            // the address and the etag of a REST request as it does those of a gRPC request.
            (None, Some(Some(value)), None) if value.unknown.is_empty() => {
                Some(Location::ContentAtResourceAddress(ContentAtResourceAddress {
                    resource_address: value.resource_address.unwrap_or_default(),
                    resource_etag: value.resource_etag.unwrap_or_default(),
                }))
            },
            (None, None, Some(Some(value))) => Some(Location::FolderAddress(value)),
            _ => None,
        };

        Ok(Self { location })
    }
}

impl PartialSchema for nvidia::omniverse::metadata::v1beta2::ResourceLocation {
    fn schema() -> utoipa::openapi::RefOr<utoipa::openapi::schema::Schema> {
        use utoipa::openapi::{
            schema::{AdditionalProperties, Schema},
            RefOr,
        };

        let mut schema = SerializableResourceLocationV1beta2::schema();
        if let RefOr::T(Schema::OneOf(one_of)) = &mut schema {
            for item in &mut one_of.items {
                if let RefOr::T(Schema::Object(object)) = item {
                    object.additional_properties = Some(Box::new(AdditionalProperties::FreeForm(false)));
                }
            }
        }

        schema
    }
}

impl ToSchema for nvidia::omniverse::metadata::v1beta2::ResourceLocation {}

pub(crate) mod batch_entry_error_code_serde {
    use serde::{ser::Error, Deserialize, Deserializer, Serialize, Serializer};

    pub fn serialize<S: Serializer>(code: &i32, serializer: S) -> Result<S::Ok, S::Error> {
        use crate::nvidia::omniverse::storage::metadata::v1alpha::batch_error_entry::Code::*;

        let wrapper = match *code {
            c if c == InvalidArgument as i32 => Wrapper::InvalidArgument,
            c if c == NotFound as i32 => Wrapper::NotFound,
            c if c == PermissionDenied as i32 => Wrapper::PermissionDenied,
            c if c == FailedPrecondition as i32 => Wrapper::FailedPrecondition,
            c if c == Internal as i32 => Wrapper::Internal,
            c if c == ResourceExhausted as i32 => Wrapper::ResourceExhausted,
            c if c == Unavailable as i32 => Wrapper::Unavailable,
            c => {
                return Err(S::Error::custom(format!(
                    "unexpected batch entry error code value {c:?}"
                )))
            },
        };

        wrapper.serialize(serializer)
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<i32, D::Error> {
        use crate::nvidia::omniverse::storage::metadata::v1alpha::batch_error_entry::Code::*;

        let wrapper = Wrapper::deserialize(deserializer)?;
        Ok(match wrapper {
            Wrapper::InvalidArgument => InvalidArgument as i32,
            Wrapper::NotFound => NotFound as i32,
            Wrapper::PermissionDenied => PermissionDenied as i32,
            Wrapper::FailedPrecondition => FailedPrecondition as i32,
            Wrapper::Internal => Internal as i32,
            Wrapper::ResourceExhausted => ResourceExhausted as i32,
            Wrapper::Unavailable => Unavailable as i32,
        })
    }

    #[derive(Serialize, Deserialize)]
    enum Wrapper {
        #[serde(rename = "invalid_argument")]
        InvalidArgument,
        #[serde(rename = "not_found")]
        NotFound,
        #[serde(rename = "permission_denied")]
        PermissionDenied,
        #[serde(rename = "failed_precondition")]
        FailedPrecondition,
        #[serde(rename = "internal")]
        Internal,
        #[serde(rename = "resource_exhausted")]
        ResourceExhausted,
        #[serde(rename = "unavailable")]
        Unavailable,
    }
}

pub(crate) mod batch_entry_error_code_serde_v1beta2 {
    use serde::{ser::Error, Deserialize, Deserializer, Serialize, Serializer};

    pub fn serialize<S: Serializer>(code: &i32, serializer: S) -> Result<S::Ok, S::Error> {
        use crate::nvidia::omniverse::metadata::v1beta2::batch_error_entry::Code::*;

        let wrapper = match *code {
            c if c == InvalidArgument as i32 => Wrapper::InvalidArgument,
            c if c == NotFound as i32 => Wrapper::NotFound,
            c if c == PermissionDenied as i32 => Wrapper::PermissionDenied,
            c if c == FailedPrecondition as i32 => Wrapper::FailedPrecondition,
            c if c == Internal as i32 => Wrapper::Internal,
            c if c == ResourceExhausted as i32 => Wrapper::ResourceExhausted,
            c if c == Unavailable as i32 => Wrapper::Unavailable,
            c => {
                return Err(S::Error::custom(format!(
                    "unexpected batch entry error code value {c:?}"
                )))
            },
        };

        wrapper.serialize(serializer)
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<i32, D::Error> {
        use crate::nvidia::omniverse::metadata::v1beta2::batch_error_entry::Code::*;

        let wrapper = Wrapper::deserialize(deserializer)?;
        Ok(match wrapper {
            Wrapper::InvalidArgument => InvalidArgument as i32,
            Wrapper::NotFound => NotFound as i32,
            Wrapper::PermissionDenied => PermissionDenied as i32,
            Wrapper::FailedPrecondition => FailedPrecondition as i32,
            Wrapper::Internal => Internal as i32,
            Wrapper::ResourceExhausted => ResourceExhausted as i32,
            Wrapper::Unavailable => Unavailable as i32,
        })
    }

    #[derive(Serialize, Deserialize)]
    enum Wrapper {
        #[serde(rename = "invalid_argument")]
        InvalidArgument,
        #[serde(rename = "not_found")]
        NotFound,
        #[serde(rename = "permission_denied")]
        PermissionDenied,
        #[serde(rename = "failed_precondition")]
        FailedPrecondition,
        #[serde(rename = "internal")]
        Internal,
        #[serde(rename = "resource_exhausted")]
        ResourceExhausted,
        #[serde(rename = "unavailable")]
        Unavailable,
    }
}

/// Reads a member that is present, keeping an explicit `null` apart from an absent member: a v1beta2 location member
/// is not nullable, so a `null` one must not let the location be read as another member alone.
fn deserialize_present<'de, D, T>(deserializer: D) -> Result<Option<Option<T>>, D::Error>
where
    D: Deserializer<'de>,
    T: Deserialize<'de>,
{
    Option::<T>::deserialize(deserializer).map(Some)
}

#[cfg(test)]
mod tests {
    use serde::Serialize;
    use serde_json::{json, Value};
    use utoipa::PartialSchema;

    #[test]
    fn test_v1alpha_batch_outcomes_use_lowercase_member_names() {
        use crate::nvidia::omniverse::storage::metadata::v1alpha::{
            batch_error_entry::Code, delete_metadata_batch_response_entry, get_metadata_batch_response_entry,
            update_metadata_batch_response_entry, BatchErrorEntry, DeleteMetadataBatchResponseEntrySuccess,
        };

        let error = || BatchErrorEntry {
            code: Code::NotFound as i32,
            ..Default::default()
        };

        assert_member(get_metadata_batch_response_entry::Outcome::Error(error()), "error");
        assert_member(update_metadata_batch_response_entry::Outcome::Error(error()), "error");
        assert_member(
            delete_metadata_batch_response_entry::Outcome::Success(DeleteMetadataBatchResponseEntrySuccess {}),
            "success",
        );
        assert_outcome_schema::<get_metadata_batch_response_entry::Outcome>();
        assert_outcome_schema::<update_metadata_batch_response_entry::Outcome>();
        assert_outcome_schema::<delete_metadata_batch_response_entry::Outcome>();
    }

    #[test]
    fn test_v1beta_batch_outcomes_use_lowercase_member_names() {
        use crate::nvidia::omniverse::metadata::v1beta::{
            batch_error_entry::Code, delete_metadata_batch_response_entry, get_metadata_batch_response_entry,
            update_metadata_batch_response_entry, BatchErrorEntry, DeleteMetadataBatchResponseEntrySuccess,
        };

        let error = || BatchErrorEntry {
            code: Code::NotFound as i32,
            ..Default::default()
        };

        assert_member(get_metadata_batch_response_entry::Outcome::Error(error()), "error");
        assert_member(update_metadata_batch_response_entry::Outcome::Error(error()), "error");
        assert_member(
            delete_metadata_batch_response_entry::Outcome::Success(DeleteMetadataBatchResponseEntrySuccess {}),
            "success",
        );
        assert_outcome_schema::<get_metadata_batch_response_entry::Outcome>();
        assert_outcome_schema::<update_metadata_batch_response_entry::Outcome>();
        assert_outcome_schema::<delete_metadata_batch_response_entry::Outcome>();
    }

    #[test]
    fn test_v1beta2_batch_outcomes_use_lowercase_member_names() {
        use crate::nvidia::omniverse::metadata::v1beta2::{
            batch_error_entry::Code, delete_metadata_batch_response_entry, get_metadata_batch_response_entry,
            update_metadata_batch_response_entry, BatchErrorEntry, DeleteMetadataBatchResponseEntrySuccess,
        };

        let error = || BatchErrorEntry {
            code: Code::NotFound as i32,
            ..Default::default()
        };

        assert_member(get_metadata_batch_response_entry::Outcome::Error(error()), "error");
        assert_member(update_metadata_batch_response_entry::Outcome::Error(error()), "error");
        assert_member(
            delete_metadata_batch_response_entry::Outcome::Success(DeleteMetadataBatchResponseEntrySuccess {}),
            "success",
        );
        assert_outcome_schema::<get_metadata_batch_response_entry::Outcome>();
        assert_outcome_schema::<update_metadata_batch_response_entry::Outcome>();
        assert_outcome_schema::<delete_metadata_batch_response_entry::Outcome>();
    }

    #[test]
    fn test_v1beta2_resource_locations_are_read_by_member() {
        use crate::nvidia::omniverse::metadata::v1beta2::{
            resource_location::Location, ContentAtResourceAddress, ResourceLocation,
        };

        let read = |value: Value| {
            serde_json::from_value::<ResourceLocation>(value)
                .expect("failed to read resource location")
                .location
        };

        assert_eq!(
            read(json!({ "resource_address": "https://h/o" })),
            Some(Location::ResourceAddress("https://h/o".to_owned()))
        );
        assert_eq!(
            read(json!({
                "content_at_resource_address": { "resource_address": "https://h/o", "resource_etag": "\"e1\"" },
            })),
            Some(Location::ContentAtResourceAddress(ContentAtResourceAddress {
                resource_address: "https://h/o".to_owned(),
                resource_etag: "\"e1\"".to_owned(),
            }))
        );
        assert_eq!(
            read(json!({ "folder_address": "https://h/f/" })),
            Some(Location::FolderAddress("https://h/f/".to_owned()))
        );
        assert_eq!(read(json!({})), None);
    }

    #[test]
    fn test_v1beta2_resource_location_of_another_shape_reads_as_empty_location() {
        use crate::nvidia::omniverse::metadata::v1beta2::ResourceLocation;

        let read = |value: Value| {
            serde_json::from_value::<ResourceLocation>(value)
                .expect("failed to read resource location")
                .location
        };

        assert_eq!(read(json!({ "resource": { "resource_address": "https://h/o" } })), None);
        assert_eq!(
            read(json!({ "resource_address": "https://h/o", "resource_etag": "\"e1\"" })),
            None
        );
        assert_eq!(
            read(json!({ "folder_address": "https://h/f/", "resource_etag": "\"e1\"" })),
            None
        );
        assert_eq!(read(json!({ "resource_etag": "\"e1\"" })), None);
        assert_eq!(
            read(json!({ "resource_address": "https://h/o", "folder_address": "https://h/f/" })),
            None
        );
        assert_eq!(
            read(json!({ "resource_address": "https://h/o", "content_at_resource_address": null })),
            None
        );
        assert_eq!(
            read(json!({ "resource_address": "https://h/o", "folder_address": null })),
            None
        );
        assert_eq!(read(json!({ "resource_address": null })), None);
        assert_eq!(
            read(json!({
                "content_at_resource_address": { "resource_address": "https://h/o", "resource_etag": "e1", "x": 1 },
            })),
            None
        );
    }

    #[test]
    fn test_v1beta2_resource_location_schema_holds_exactly_one_member() {
        use crate::nvidia::omniverse::metadata::v1beta2::ResourceLocation;

        let schema = serde_json::to_value(ResourceLocation::schema()).expect("failed to serialize location schema");
        let variants = schema["oneOf"].as_array().expect("location schema is not a oneOf");

        assert_eq!(
            variants
                .iter()
                .map(|variant| (variant["required"].clone(), variant["additionalProperties"].clone()))
                .collect::<Vec<_>>(),
            vec![
                (json!(["resource_address"]), json!(false)),
                (json!(["content_at_resource_address"]), json!(false)),
                (json!(["folder_address"]), json!(false)),
            ]
        );
        assert_eq!(
            variants[1]["properties"]["content_at_resource_address"]["additionalProperties"],
            json!(false)
        );
        assert_eq!(
            variants[1]["properties"]["content_at_resource_address"]["required"],
            json!(["resource_address", "resource_etag"])
        );
        assert_eq!(
            variants[1]["properties"]["content_at_resource_address"]["properties"]["resource_etag"]["maxLength"],
            json!(1024)
        );
    }

    fn assert_member(outcome: impl Serialize, member: &str) {
        let serialized = serde_json::to_value(outcome).expect("failed to serialize outcome");

        assert_eq!(
            serialized.as_object().map(|object| object.keys().cloned().collect()),
            Some(vec![member.to_owned()])
        );
    }

    fn assert_outcome_schema<T: PartialSchema>() {
        let schema = serde_json::to_value(T::schema()).expect("failed to serialize outcome schema");
        let required = schema["oneOf"]
            .as_array()
            .expect("outcome schema is not a oneOf")
            .iter()
            .map(|variant| variant["required"].clone())
            .collect::<Vec<Value>>();

        assert_eq!(required, vec![json!(["success"]), json!(["error"])]);
    }
}

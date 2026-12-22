// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use crate::error::Error;
use bytes::Bytes;
use serde::{Deserialize, Serialize};
use storage_core_protos::google;

/// Build a FileObject-native-metadata map from raw backend string key/values.
/// Backend object metadata (S3 `x-amz-meta-*`, Azure blob metadata) is a string
/// map already present on stat/read/write responses; each value is wrapped as a
/// protobuf string `Value`. Callers pass metadata the backend already returned,
/// so this adds no extra request.
/// Approximate serialized byte size of a native-metadata map, for cache weighing. Values are
/// client-controlled, so this must be counted against cache byte budgets.
pub fn native_metadata_size(map: &std::collections::HashMap<String, google::protobuf::Value>) -> usize {
    use google::protobuf::value::Kind;
    map.iter()
        .map(|(k, v)| {
            let value_len = match &v.kind {
                Some(Kind::StringValue(s)) => s.len(),
                _ => std::mem::size_of::<google::protobuf::Value>(),
            };
            k.len() + value_len
        })
        .sum()
}

pub fn native_metadata_from_strings<I>(entries: I) -> std::collections::HashMap<String, google::protobuf::Value>
where
    I: IntoIterator<Item = (String, String)>,
{
    entries
        .into_iter()
        .map(|(k, v)| {
            (
                k,
                google::protobuf::Value {
                    kind: Some(google::protobuf::value::Kind::StringValue(v)),
                },
            )
        })
        .collect()
}

/// Why a FileObject-native-metadata map is malformed. These are API-level checks that hold for
/// every backend: the map must be a JSON object of JSON values. Backend-specific key and value
/// constraints are checked only by a backend that stores native metadata.
#[derive(Debug, snafu::Snafu)]
#[snafu(visibility(pub(crate)), context(suffix(false)))]
pub enum NativeMetadataError {
    #[snafu(display("native metadata is not valid JSON: {source}"))]
    Json { source: serde_json::Error },

    #[snafu(display("native metadata must be a JSON object"))]
    NotAnObject,

    #[snafu(display("native metadata value for key '{key}' contains a number that is not finite"))]
    NonFiniteNumber { key: String },

    #[snafu(display("native metadata value for key '{key}' contains a value with no kind set"))]
    MissingKind { key: String },
}

/// Check that every value of a native-metadata map, at any depth, is a JSON value: every kind is
/// set and every number is finite.
pub fn validate_native_metadata(
    map: &std::collections::HashMap<String, google::protobuf::Value>,
) -> Result<(), NativeMetadataError> {
    use google::protobuf::value::Kind;

    fn check(key: &str, value: &google::protobuf::Value) -> Result<(), NativeMetadataError> {
        match &value.kind {
            None => MissingKind { key }.fail(),
            Some(Kind::NumberValue(number)) if !number.is_finite() => NonFiniteNumber { key }.fail(),
            Some(Kind::StructValue(object)) => object.fields.values().try_for_each(|value| check(key, value)),
            Some(Kind::ListValue(list)) => list.values.iter().try_for_each(|value| check(key, value)),
            Some(_) => Ok(()),
        }
    }

    map.iter().try_for_each(|(key, value)| check(key, value))
}

/// Parse native metadata sent as a JSON object, as REST clients send it in a header. JSON has no
/// non-finite numbers, so a parsed map always passes [`validate_native_metadata`].
pub fn native_metadata_from_json(
    text: &str,
) -> Result<std::collections::HashMap<String, google::protobuf::Value>, NativeMetadataError> {
    use snafu::ResultExt;

    match serde_json::from_str(text).context(Json)? {
        object @ serde_json::Value::Object(_) => serde_json::from_value(object).context(Json),
        _ => NotAnObject.fail(),
    }
}

/// The ResourceInfo message contains the information about a single data object
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ResourceInfo {
    /// Encoded identity of the data object, served as `resource_identity` by v1alpha and v1beta
    pub encoded_identity: String,
    /// The plain, unversioned address of the object -- the form Write, Delete and Move must be given.
    #[serde(default)]
    pub resource_address: String,
    /// The versioned address of the exact instance, where the backend has one. Unset on a backend
    /// without versions, so its presence is also the signal that a client can pin at all.
    #[serde(default)]
    pub versioned_resource_address: Option<String>,
    /// Validator (etag) of the exact instance, served as `etag` from v1beta2 on, where it must be a strong ETag
    #[serde(default)]
    pub etag: String,
    /// Size of the data object
    pub data_object_size: Option<u64>,
    /// Last modified timestamp of the data object
    #[serde(with = "crate::serde_helpers::option_timestamp")]
    pub last_modified_timestamp: Option<google::protobuf::Timestamp>,
    /// FileObject-native metadata (backend key/values, e.g. `x-amz-meta-*` /
    /// blob metadata) returned on the free stat/read/write paths. Empty unless
    /// the backend has native metadata enabled and the object carries entries.
    #[serde(default, with = "crate::serde_helpers::native_metadata_map")]
    pub native_metadata: std::collections::HashMap<String, google::protobuf::Value>,
}

#[derive(Debug, Clone)]
pub struct AddressInfo {
    /// The plain, unversioned address of the object
    pub resource_address: String,
    /// The versioned address of the exact instance, where the backend has one
    pub versioned_resource_address: Option<String>,
    /// First-class validator (etag) of the object at that address
    pub etag: String,
    /// Size of the data object
    pub data_object_size: Option<u64>,
    /// Last modified timestamp of the data object
    pub last_modified_timestamp: Option<google::protobuf::Timestamp>,
}

/// Information about a redirect
#[derive(Debug, Clone)]
pub struct Redirect {
    /// URL that can be used to retrieve the data object
    pub redirect_target_url: String,
    /// Method type to access, case-insensitive
    pub method: String,
    /// Pack of headers that client should use to access cloud storage
    pub additional_headers: Vec<Header>,
}

/// HTTP header
#[derive(Debug, Clone)]
pub struct Header {
    /// Name of the header
    pub name: String,
    /// Value of the header
    pub value: String,
}

#[derive(Debug, Clone)]
pub enum ReadPart {
    // Metadata
    ResourceInfo(ResourceInfo),
    // Chunk of data to send
    Chunk(Bytes),
    // Redirect for presigned URL
    Redirect(Redirect),
}

#[derive(Debug, Clone)]
pub struct CompletedUploadPart {
    pub part_number: u32,
    pub headers: Vec<Header>,
}

#[derive(Debug, Clone)]
pub enum WritePart {
    // Write Chunks Accepted
    WriteChunksAccepted,
    // Resource Identity and Metadata
    ResourceInfo(ResourceInfo),
    // Redirect for presigned URL
    Redirect(WriteRedirect),
    // Multipart Upload
    MultipartUpload(MultipartUpload),
}

#[derive(Debug, Clone)]
pub enum UploadMethod {
    Unspecified,
    Post,
    Put,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DownloadPreference {
    Unspecified,
    Body,
    Redirect,
}

impl From<i32> for DownloadPreference {
    fn from(value: i32) -> Self {
        match value {
            0 => DownloadPreference::Unspecified,
            1 => DownloadPreference::Body,
            2 => DownloadPreference::Redirect,
            _ => DownloadPreference::Unspecified,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum UploadPreference {
    Unspecified,
    Body,
    Redirect,
    Multipart,
}

impl From<i32> for UploadPreference {
    fn from(value: i32) -> Self {
        match value {
            0 => UploadPreference::Unspecified,
            1 => UploadPreference::Body,
            2 => UploadPreference::Redirect,
            3 => UploadPreference::Multipart,
            _ => UploadPreference::Unspecified,
        }
    }
}

#[derive(Debug, Clone)]
pub struct WriteRedirect {
    pub redirect_target_url: String,
    pub method: UploadMethod,
    pub additional_headers: Vec<Header>,
    pub completion_header_names: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct MultipartUpload {
    pub upload_id: String,
    pub first_part_write_redirect: WriteRedirect,
    pub maximum_parts_number: Option<u32>,
    pub minimum_size_per_part: Option<u64>,
    pub maximum_size_per_part: Option<u64>,
}

impl From<UploadMethod> for i32 {
    fn from(value: UploadMethod) -> Self {
        match value {
            UploadMethod::Unspecified => 0,
            UploadMethod::Post => 1,
            UploadMethod::Put => 2,
        }
    }
}

/// The plain address, versioned address and etag that a backend resource identity encodes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IdentityAddress {
    /// The identity URL without its etag, version and metadata parameters. Other query parameters
    /// are part of the address and are kept.
    pub resource_address: String,
    /// `resource_address` with the identity's `version-id`, where it names a real version. S3
    /// reports `null` for objects written before versioning was enabled; that names no instance.
    pub versioned_resource_address: Option<String>,
    /// The identity's etag, or empty when it carries none.
    pub etag: String,
}

impl IdentityAddress {
    /// Splits a backend resource identity (`<address>?etag=..&version-id=..`) into the address
    /// fields v1beta2 reports. Used where only the identity survived, such as cache entries filled
    /// through v1alpha or v1beta.
    pub fn parse(identity: &str) -> Result<Self, url::ParseError> {
        let mut url = url::Url::parse(identity)?;
        let mut etag = String::new();
        let mut version_id = None;
        let mut address_params = Vec::new();
        for (name, value) in url.query_pairs() {
            match name.to_ascii_lowercase().as_str() {
                "etag" => etag = value.into_owned(),
                "version-id" => version_id = Some(value.into_owned()),
                // Older identities may still carry these. They are not part of an address.
                "content-length" | "last-modified" => {},
                _ => address_params.push((name.into_owned(), value.into_owned())),
            }
        }
        url.set_query(None);
        if !address_params.is_empty() {
            url.query_pairs_mut().extend_pairs(&address_params);
        }
        let resource_address = url.to_string();
        let versioned_resource_address = version_id.filter(|v| !v.is_empty() && v != "null").map(|v| {
            url.query_pairs_mut().append_pair("version-id", &v);
            url.to_string()
        });
        Ok(Self {
            resource_address,
            versioned_resource_address,
            etag,
        })
    }

    /// The backend resource identity these fields encode, the inverse of [`IdentityAddress::parse`].
    /// v1beta2 reports only the address fields, while the backends still read through an identity.
    pub fn to_identity(&self) -> Result<String, url::ParseError> {
        let mut url = url::Url::parse(
            self.versioned_resource_address
                .as_deref()
                .unwrap_or(&self.resource_address),
        )?;
        if !self.etag.is_empty() {
            url.query_pairs_mut().append_pair("etag", &self.etag);
        }
        Ok(url.to_string())
    }
}

/// `url` without its `etag` query parameters; every other parameter is kept in order.
fn without_etag(mut url: url::Url) -> url::Url {
    if !url.query_pairs().any(|(name, _)| name.eq_ignore_ascii_case("etag")) {
        return url;
    }
    let kept: Vec<_> = url
        .query_pairs()
        .filter(|(name, _)| !name.eq_ignore_ascii_case("etag"))
        .map(|(name, value)| (name.into_owned(), value.into_owned()))
        .collect();
    url.set_query(None);
    if !kept.is_empty() {
        url.query_pairs_mut().extend_pairs(&kept);
    }
    url
}

/// An etag-versioned address: `resource_address` with the strong etag, quotes included, appended
/// as the `etag` query parameter, e.g. `<resource_address>?etag=%220x8DC1A2B3C4D5E6F%22`. Callers
/// such as a URL remapper may pass one to name an instance on storage without versions; it names
/// the instance only while the object still has that etag (see [`pinned_etag`]). Responses never
/// report one: v1beta2 leaves `versioned_resource_address` unset on storage without versions.
pub fn etag_versioned_address(resource_address: &str, strong_etag: &str) -> Result<String, url::ParseError> {
    let mut url = without_etag(url::Url::parse(resource_address)?);
    url.query_pairs_mut().append_pair("etag", strong_etag);
    Ok(url.to_string())
}

/// The etag a v1beta2 address pins when it is an etag-versioned address
/// (`<address>?etag=<etag>`, see [`etag_versioned_address`]): a Read or Stat of it succeeds only
/// while the object still has that etag. `None` for any other address, including one with a
/// `version-id`, which names its instance by the version.
pub fn pinned_etag(address: &str) -> Option<String> {
    let url = url::Url::parse(address).ok()?;
    if url
        .query_pairs()
        .any(|(name, _)| name.eq_ignore_ascii_case("version-id"))
    {
        return None;
    }
    url.query_pairs()
        .find(|(name, _)| name.eq_ignore_ascii_case("etag"))
        .map(|(_, value)| value.into_owned())
}

/// The address that names this instance, as v1beta `VersionInfo.resource_address` reports it:
/// the backend's versioned address (`?version-id=`, the same one v1beta2 reports). Empty on
/// storage without versions.
pub fn version_resource_address(info: &ResourceInfo) -> String {
    info.versioned_resource_address.clone().unwrap_or_default()
}

/// `address` without the etag an etag-versioned address carries: the plain address whose current
/// instance the etag is compared with. Other query parameters are kept.
pub fn unpinned_address(address: &str) -> Result<String, url::ParseError> {
    Ok(without_etag(url::Url::parse(address)?).to_string())
}

#[cfg(test)]
mod identity_address_tests {
    use super::IdentityAddress;

    #[test]
    fn identity_splits_into_plain_address_versioned_address_and_etag() {
        let parsed = IdentityAddress::parse("https://example.com/object?tenant=west&etag=%22e1%22&version-id=v1")
            .expect("valid identity");
        assert_eq!(parsed.resource_address, "https://example.com/object?tenant=west");
        assert_eq!(
            parsed.versioned_resource_address.as_deref(),
            Some("https://example.com/object?tenant=west&version-id=v1")
        );
        assert_eq!(parsed.etag, "\"e1\"");
    }

    #[test]
    fn unversioned_and_s3_null_versions_have_no_versioned_address() {
        for identity in [
            "https://example.com/object?etag=e1",
            "https://example.com/object?etag=e1&version-id=null",
            "https://example.com/object?etag=e1&version-id=",
        ] {
            let parsed = IdentityAddress::parse(identity).expect("valid identity");
            assert_eq!(parsed.resource_address, "https://example.com/object");
            assert!(parsed.versioned_resource_address.is_none(), "{identity}");
        }
    }

    #[test]
    fn identity_round_trips_through_its_address_fields() {
        for identity in [
            "https://example.com/object?tenant=west&version-id=v1&etag=%22e1%22",
            "https://example.com/object?etag=%22e1%22",
        ] {
            let parsed = IdentityAddress::parse(identity).expect("valid identity");
            let rebuilt = parsed.to_identity().expect("valid address");
            assert_eq!(
                IdentityAddress::parse(&rebuilt).expect("valid identity"),
                parsed,
                "{rebuilt}"
            );
        }
    }
}

#[cfg(test)]
mod etag_versioned_address_tests {
    use super::{etag_versioned_address, pinned_etag, unpinned_address};

    const PLAIN: &str = "https://example.com/c/object?tenant=west";
    const PINNED: &str = "https://example.com/c/object?tenant=west&etag=%220x8DC1A2B3C4D5E6F%22";

    #[test]
    fn strong_etag_is_appended_as_a_percent_encoded_query_value() {
        assert_eq!(
            etag_versioned_address("https://example.com/c/object", "\"0x8DC1A2B3C4D5E6F\"").unwrap(),
            "https://example.com/c/object?etag=%220x8DC1A2B3C4D5E6F%22"
        );
        assert_eq!(etag_versioned_address(PLAIN, "\"0x8DC1A2B3C4D5E6F\"").unwrap(), PINNED);
        // The address of an etag-versioned address is replaced, not repeated.
        assert_eq!(etag_versioned_address(PINNED, "\"0x8DC1A2B3C4D5E6F\"").unwrap(), PINNED);
    }

    #[test]
    fn pinned_etag_is_read_back_from_the_address() {
        assert_eq!(pinned_etag(PINNED).as_deref(), Some("\"0x8DC1A2B3C4D5E6F\""));
        assert_eq!(unpinned_address(PINNED).unwrap(), PLAIN);
        assert_eq!(pinned_etag(PLAIN), None);
        // A version-id names the instance; the etag is not what pins it.
        assert_eq!(
            pinned_etag("https://example.com/c/object?version-id=v1&etag=%22e%22"),
            None
        );
        assert_eq!(pinned_etag("not a url"), None);
    }

    #[test]
    fn version_resource_address_is_the_backend_version_or_empty() {
        let info = |versioned: Option<&str>, etag: &str| super::ResourceInfo {
            encoded_identity: String::new(),
            resource_address: PLAIN.to_string(),
            versioned_resource_address: versioned.map(str::to_string),
            etag: etag.to_string(),
            data_object_size: None,
            last_modified_timestamp: None,
            native_metadata: Default::default(),
        };
        let versioned = "https://example.com/c/object?tenant=west&version-id=v1";
        assert_eq!(
            super::version_resource_address(&info(Some(versioned), "\"e\"")),
            versioned
        );
        assert_eq!(super::version_resource_address(&info(None, "0x8DC1A2B3C4D5E6F")), "");
        assert_eq!(super::version_resource_address(&info(None, "")), "");
    }

    #[test]
    fn v1beta2_reports_no_versioned_address_without_a_backend_version() {
        use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::ResourceInfo as Wire;
        let info = |versioned: Option<&str>| super::ResourceInfo {
            encoded_identity: String::new(),
            resource_address: PLAIN.to_string(),
            versioned_resource_address: versioned.map(str::to_string),
            etag: "0x8DC1A2B3C4D5E6F".to_string(),
            data_object_size: None,
            last_modified_timestamp: None,
            native_metadata: Default::default(),
        };
        let unversioned = Wire::try_from(info(None)).unwrap();
        assert_eq!(unversioned.versioned_resource_address, None);
        assert_eq!(unversioned.resource_address, PLAIN);
        assert_eq!(unversioned.etag, "\"0x8DC1A2B3C4D5E6F\"");
        let versioned = Wire::try_from(info(Some("https://example.com/c/object?tenant=west&version-id=v1"))).unwrap();
        assert_eq!(
            versioned.versioned_resource_address.as_deref(),
            Some("https://example.com/c/object?tenant=west&version-id=v1")
        );
        let listed = Wire::try_from(super::AddressInfo {
            resource_address: PLAIN.to_string(),
            versioned_resource_address: None,
            etag: "\"0x8DC1A2B3C4D5E6F\"".to_string(),
            data_object_size: None,
            last_modified_timestamp: None,
        })
        .unwrap();
        assert_eq!(listed.versioned_resource_address, None);
    }
}

#[cfg(test)]
mod strong_etag_tests {
    use super::v1beta2::strong_etag;

    #[test]
    fn quoted_etag_is_kept_and_bare_etag_is_quoted() {
        assert_eq!(strong_etag("\"0x8DC1\"", "a").unwrap(), "\"0x8DC1\"");
        assert_eq!(strong_etag("abc-2", "a").unwrap(), "\"abc-2\"");
    }

    #[test]
    fn empty_weak_and_malformed_etags_are_rejected() {
        for etag in ["", "W/\"abc\"", "\"a\"b\"", "a b", "\""] {
            assert!(strong_etag(etag, "a").is_err(), "{etag:?}");
        }
    }
}

pub mod v1alpha {
    // v1alpha keeps serving the resource identity surface it has always had; it is deprecated in
    // favour of the v1beta2 address and ETag.
    #![allow(deprecated)]

    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1alpha::{
        AddressInfo, CompletedUploadPart, CreateMultipartUploadResponse, Header, Metadata, Redirect, ResourceIdentity,
        ResourceInfo, WriteRedirectProperties,
    };

    impl From<super::ResourceInfo> for ResourceInfo {
        fn from(value: super::ResourceInfo) -> Self {
            Self {
                resource_identity: Some(ResourceIdentity {
                    encoded_identity: value.encoded_identity,
                }),
                metadata: Some(Metadata {
                    data_object_size: value.data_object_size,
                    last_modified_timestamp: value.last_modified_timestamp,
                    native_metadata: value.native_metadata,
                }),
            }
        }
    }

    impl TryFrom<ResourceInfo> for super::ResourceInfo {
        type Error = super::Error;
        fn try_from(value: ResourceInfo) -> Result<Self, Self::Error> {
            let encoded_identity = value
                .resource_identity
                .map(|r| r.encoded_identity)
                .ok_or_else(|| super::Error::internal("Resource info has no resource identity"))?;
            let (data_object_size, last_modified_timestamp, native_metadata) = match value.metadata {
                Some(m) => (m.data_object_size, m.last_modified_timestamp, m.native_metadata),
                None => (None, None, Default::default()),
            };
            Ok(Self {
                encoded_identity,
                // The v1alpha proto has no first-class address or etag.
                resource_address: String::new(),
                versioned_resource_address: None,
                etag: String::new(),
                data_object_size,
                last_modified_timestamp,
                native_metadata,
            })
        }
    }

    impl From<super::AddressInfo> for AddressInfo {
        fn from(value: super::AddressInfo) -> Self {
            Self {
                resource_address: value.resource_address,
                metadata: Some(Metadata {
                    data_object_size: value.data_object_size,
                    last_modified_timestamp: value.last_modified_timestamp,
                    native_metadata: Default::default(),
                }),
            }
        }
    }

    impl From<super::ResourceInfo> for Metadata {
        fn from(value: super::ResourceInfo) -> Self {
            Self {
                data_object_size: value.data_object_size,
                last_modified_timestamp: value.last_modified_timestamp,
                native_metadata: value.native_metadata,
            }
        }
    }

    #[allow(deprecated)]
    impl From<super::Redirect> for Redirect {
        fn from(value: super::Redirect) -> Self {
            Self {
                redirect_target_url: value.redirect_target_url,
                method: value.method,
                additional_headers: value
                    .additional_headers
                    .into_iter()
                    .map(|h| Header {
                        name: h.name,
                        value: h.value,
                    })
                    .collect(),
            }
        }
    }

    impl From<super::Header> for Header {
        fn from(value: super::Header) -> Self {
            Self {
                name: value.name,
                value: value.value,
            }
        }
    }

    impl From<Header> for super::Header {
        fn from(value: Header) -> Self {
            Self {
                name: value.name,
                value: value.value,
            }
        }
    }

    impl From<super::WriteRedirect> for WriteRedirectProperties {
        fn from(value: super::WriteRedirect) -> Self {
            Self {
                redirect_target_url: value.redirect_target_url,
                method: value.method.into(),
                additional_headers: value.additional_headers.into_iter().map(|h| h.into()).collect(),
                completion_header_names: value.completion_header_names,
            }
        }
    }

    impl From<super::MultipartUpload> for CreateMultipartUploadResponse {
        fn from(value: super::MultipartUpload) -> Self {
            Self {
                upload_id: value.upload_id,
                first_part_write_redirect: Some(value.first_part_write_redirect.into()),
                maximum_parts_number: value.maximum_parts_number,
                minimum_size_per_part: value.minimum_size_per_part,
                maximum_size_per_part: value.maximum_size_per_part,
            }
        }
    }

    impl From<CompletedUploadPart> for super::CompletedUploadPart {
        fn from(value: CompletedUploadPart) -> Self {
            Self {
                part_number: value.part_number,
                headers: value.headers.into_iter().map(|h| h.into()).collect(),
            }
        }
    }
}

pub mod v1beta {
    // v1beta keeps serving the resource identity surface it has always had; it is deprecated in
    // favour of the v1beta2 address and ETag.
    #![allow(deprecated)]

    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta::{
        AddressInfo, CompletedUploadPart, CreateMultipartUploadResponse, Header, Metadata, Redirect, ResourceIdentity,
        ResourceInfo, WriteRedirectProperties,
    };

    impl From<super::ResourceInfo> for ResourceInfo {
        fn from(value: super::ResourceInfo) -> Self {
            Self {
                resource_identity: Some(ResourceIdentity {
                    encoded_identity: value.encoded_identity,
                }),
                metadata: Some(Metadata {
                    data_object_size: value.data_object_size,
                    last_modified_timestamp: value.last_modified_timestamp,
                }),
            }
        }
    }

    impl TryFrom<ResourceInfo> for super::ResourceInfo {
        type Error = super::Error;
        fn try_from(value: ResourceInfo) -> Result<Self, Self::Error> {
            Ok(Self {
                encoded_identity: value
                    .resource_identity
                    .map(|r| r.encoded_identity)
                    .ok_or_else(|| super::Error::internal("Resource info has no resource identity"))?,
                // The v1beta proto has no first-class address or etag.
                resource_address: String::new(),
                versioned_resource_address: None,
                etag: String::new(),
                data_object_size: value.metadata.and_then(|m| m.data_object_size),
                last_modified_timestamp: value.metadata.and_then(|m| m.last_modified_timestamp),
                native_metadata: Default::default(),
            })
        }
    }

    impl From<super::AddressInfo> for AddressInfo {
        fn from(value: super::AddressInfo) -> Self {
            Self {
                resource_address: value.resource_address,
                metadata: Some(Metadata {
                    data_object_size: value.data_object_size,
                    last_modified_timestamp: value.last_modified_timestamp,
                }),
            }
        }
    }

    impl From<super::ResourceInfo> for Metadata {
        fn from(value: super::ResourceInfo) -> Self {
            Self {
                data_object_size: value.data_object_size,
                last_modified_timestamp: value.last_modified_timestamp,
            }
        }
    }

    #[allow(deprecated)]
    impl From<super::Redirect> for Redirect {
        fn from(value: super::Redirect) -> Self {
            Self {
                redirect_target_url: value.redirect_target_url,
                method: value.method,
                additional_headers: value
                    .additional_headers
                    .into_iter()
                    .map(|h| Header {
                        name: h.name,
                        value: h.value,
                    })
                    .collect(),
            }
        }
    }

    impl From<super::Header> for Header {
        fn from(value: super::Header) -> Self {
            Self {
                name: value.name,
                value: value.value,
            }
        }
    }

    impl From<Header> for super::Header {
        fn from(value: Header) -> Self {
            Self {
                name: value.name,
                value: value.value,
            }
        }
    }

    impl From<super::WriteRedirect> for WriteRedirectProperties {
        fn from(value: super::WriteRedirect) -> Self {
            Self {
                redirect_target_url: value.redirect_target_url,
                method: value.method.into(),
                additional_headers: value.additional_headers.into_iter().map(|h| h.into()).collect(),
                completion_header_names: value.completion_header_names,
            }
        }
    }

    impl From<super::MultipartUpload> for CreateMultipartUploadResponse {
        fn from(value: super::MultipartUpload) -> Self {
            Self {
                upload_id: value.upload_id,
                first_part_write_redirect: Some(value.first_part_write_redirect.into()),
                maximum_parts_number: value.maximum_parts_number,
                minimum_size_per_part: value.minimum_size_per_part,
                maximum_size_per_part: value.maximum_size_per_part,
            }
        }
    }

    impl From<CompletedUploadPart> for super::CompletedUploadPart {
        fn from(value: CompletedUploadPart) -> Self {
            Self {
                part_number: value.part_number,
                headers: value.headers.into_iter().map(|h| h.into()).collect(),
            }
        }
    }
}

pub mod v1beta2 {
    use storage_core_protos::nvidia::omniverse::storage::fileobject::v1beta2::{
        CompletedUploadPart, CreateMultipartUploadResponse, Header, Metadata, Redirect, ResourceInfo,
        WriteRedirectProperties,
    };

    /// Normalizes a backend validator into the strong entity-tag v1beta2 requires (RFC 9110
    /// section 8.8.3): the opaque-tag including its double quotes, etagc characters only, never
    /// weak. A bare token is quoted; an empty, weak or otherwise malformed value is an internal
    /// error, because v1beta2 has no other way to identify an instance.
    pub fn strong_etag(etag: &str, resource_address: &str) -> Result<String, super::Error> {
        let quoted = if etag.len() >= 2 && etag.starts_with('"') && etag.ends_with('"') {
            etag.to_string()
        } else {
            format!("\"{etag}\"")
        };
        let opaque = &quoted.as_bytes()[1..quoted.len() - 1];
        let is_etagc = |b: &u8| *b == 0x21 || (0x23..=0x7e).contains(b) || *b >= 0x80;
        if etag.is_empty() || etag.starts_with("W/") || !opaque.iter().all(is_etagc) {
            return Err(super::Error::internal(format!(
                "Backend reported no strong ETag for {resource_address}: {etag:?}"
            )));
        }
        Ok(quoted)
    }

    impl TryFrom<super::ResourceInfo> for ResourceInfo {
        type Error = super::Error;
        fn try_from(value: super::ResourceInfo) -> Result<Self, Self::Error> {
            let etag = strong_etag(&value.etag, &value.resource_address)?;
            Ok(Self {
                versioned_resource_address: value.versioned_resource_address,
                etag,
                resource_address: value.resource_address,
                metadata: Some(Metadata {
                    data_object_size: value.data_object_size,
                    last_modified_timestamp: value.last_modified_timestamp,
                }),
            })
        }
    }

    impl TryFrom<ResourceInfo> for super::ResourceInfo {
        type Error = super::Error;
        fn try_from(value: ResourceInfo) -> Result<Self, Self::Error> {
            let encoded_identity = super::IdentityAddress {
                resource_address: value.resource_address.clone(),
                versioned_resource_address: value.versioned_resource_address.clone(),
                etag: value.etag.clone(),
            }
            .to_identity()
            .map_err(|e| super::Error::internal(format!("Invalid resource address {}: {e}", value.resource_address)))?;
            Ok(Self {
                encoded_identity,
                resource_address: value.resource_address,
                versioned_resource_address: value.versioned_resource_address,
                etag: value.etag,
                data_object_size: value.metadata.and_then(|m| m.data_object_size),
                last_modified_timestamp: value.metadata.and_then(|m| m.last_modified_timestamp),
                native_metadata: Default::default(),
            })
        }
    }

    impl TryFrom<super::AddressInfo> for ResourceInfo {
        type Error = super::Error;
        fn try_from(value: super::AddressInfo) -> Result<Self, Self::Error> {
            let etag = strong_etag(&value.etag, &value.resource_address)?;
            Ok(Self {
                versioned_resource_address: value.versioned_resource_address,
                etag,
                resource_address: value.resource_address,
                metadata: Some(Metadata {
                    data_object_size: value.data_object_size,
                    last_modified_timestamp: value.last_modified_timestamp,
                }),
            })
        }
    }

    impl From<super::ResourceInfo> for Metadata {
        fn from(value: super::ResourceInfo) -> Self {
            Self {
                data_object_size: value.data_object_size,
                last_modified_timestamp: value.last_modified_timestamp,
            }
        }
    }

    impl From<super::Redirect> for Redirect {
        fn from(value: super::Redirect) -> Self {
            Self {
                redirect_target_url: value.redirect_target_url,
                additional_headers: value
                    .additional_headers
                    .into_iter()
                    .map(|h| Header {
                        name: h.name,
                        value: h.value,
                    })
                    .collect(),
            }
        }
    }

    impl From<super::Header> for Header {
        fn from(value: super::Header) -> Self {
            Self {
                name: value.name,
                value: value.value,
            }
        }
    }

    impl From<Header> for super::Header {
        fn from(value: Header) -> Self {
            Self {
                name: value.name,
                value: value.value,
            }
        }
    }

    impl From<super::WriteRedirect> for WriteRedirectProperties {
        fn from(value: super::WriteRedirect) -> Self {
            Self {
                redirect_target_url: value.redirect_target_url,
                method: value.method.into(),
                additional_headers: value.additional_headers.into_iter().map(|h| h.into()).collect(),
                completion_header_names: value.completion_header_names,
            }
        }
    }

    impl From<super::MultipartUpload> for CreateMultipartUploadResponse {
        fn from(value: super::MultipartUpload) -> Self {
            Self {
                upload_id: value.upload_id,
                first_part_write_redirect: Some(value.first_part_write_redirect.into()),
                maximum_parts_number: value.maximum_parts_number,
                minimum_size_per_part: value.minimum_size_per_part,
                maximum_size_per_part: value.maximum_size_per_part,
            }
        }
    }

    impl From<CompletedUploadPart> for super::CompletedUploadPart {
        fn from(value: CompletedUploadPart) -> Self {
            Self {
                part_number: value.part_number,
                headers: value.headers.into_iter().map(|h| h.into()).collect(),
            }
        }
    }
}

#[cfg(test)]
mod native_metadata_tests {
    use super::*;
    use google::protobuf::{value::Kind, ListValue, Struct, Value};

    fn number(number: f64) -> Value {
        Value {
            kind: Some(Kind::NumberValue(number)),
        }
    }

    fn nested(value: Value) -> Value {
        Value {
            kind: Some(Kind::StructValue(Struct {
                fields: [(
                    "list".to_string(),
                    Value {
                        kind: Some(Kind::ListValue(ListValue { values: vec![value] })),
                    },
                )]
                .into(),
            })),
        }
    }

    #[test]
    fn test_validate_native_metadata_accepts_json_values() {
        let map = native_metadata_from_json(r#"{"s":"v","n":42.5,"b":true,"o":{"l":["x",7,false,null]},"z":null}"#)
            .expect("canonical metadata parses");

        validate_native_metadata(&map).expect("JSON values are valid native metadata");
    }

    #[test]
    fn test_validate_native_metadata_rejects_a_nested_non_finite_number() {
        for value in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            let map = [("key".to_string(), nested(number(value)))].into();

            let error = validate_native_metadata(&map).expect_err("a non-finite number is invalid");

            assert!(matches!(error, NativeMetadataError::NonFiniteNumber { ref key } if key == "key"));
        }
    }

    #[test]
    fn test_validate_native_metadata_rejects_a_nested_value_without_kind() {
        let map = [("key".to_string(), nested(Value { kind: None }))].into();

        let error = validate_native_metadata(&map).expect_err("a value without kind is invalid");

        assert!(matches!(error, NativeMetadataError::MissingKind { ref key } if key == "key"));
    }

    #[test]
    fn test_native_metadata_from_json_converts_every_json_type() {
        let map = native_metadata_from_json(r#"{"s":"v","n":42.5,"b":true,"l":[1],"o":{"k":"v"},"z":null}"#)
            .expect("object parses");

        assert_eq!(map.len(), 6);
        assert!(matches!(map["s"].kind, Some(Kind::StringValue(ref s)) if s == "v"));
        assert!(matches!(map["n"].kind, Some(Kind::NumberValue(n)) if n == 42.5));
        assert!(matches!(map["b"].kind, Some(Kind::BoolValue(true))));
        assert!(matches!(map["l"].kind, Some(Kind::ListValue(ref l)) if l.values.len() == 1));
        assert!(matches!(map["o"].kind, Some(Kind::StructValue(ref o)) if o.fields.len() == 1));
        assert!(matches!(map["z"].kind, Some(Kind::NullValue(_))));
    }

    #[test]
    fn test_native_metadata_from_json_rejects_malformed_json() {
        for text in ["{", r#"{"not_finite":NaN}"#] {
            let error = native_metadata_from_json(text).expect_err("malformed JSON is invalid");

            assert!(matches!(error, NativeMetadataError::Json { .. }), "{text}: {error}");
        }
    }

    #[test]
    fn test_native_metadata_from_json_rejects_a_non_object() {
        for text in ["[]", "\"text\"", "1", "null"] {
            let error = native_metadata_from_json(text).expect_err("a non-object is invalid");

            assert!(matches!(error, NativeMetadataError::NotAnObject), "{text}: {error}");
        }
    }
}

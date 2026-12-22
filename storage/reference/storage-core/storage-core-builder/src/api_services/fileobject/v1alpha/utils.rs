// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use crate::traits::fileobject::v1alpha::{Metadata, ResourceIdentity, ResourceInfo};

use std::collections::HashMap;

use http::{response::Builder, HeaderMap, HeaderName, StatusCode};
use storage_core_protos::google::protobuf::Value;
use storage_core_util::error_limited;

use crate::api_services::error::StorageApiServiceError;

/// The header a REST write carries FileObject-native metadata in, as a JSON object.
pub const NATIVE_METADATA_HEADER: &str = "x-nvidia-omniverse-storage-native-metadata";

/// Read the native metadata a REST write carries in [`NATIVE_METADATA_HEADER`]. Without the header
/// the map is empty; a header that is not a JSON object of JSON values is an invalid argument.
pub fn native_metadata_from_headers(headers: &HeaderMap) -> Result<HashMap<String, Value>, StorageApiServiceError> {
    let Some(value) = headers.get(NATIVE_METADATA_HEADER) else {
        return Ok(HashMap::new());
    };
    // Decode as UTF-8 rather than with `HeaderValue::to_str`, which rejects every non-ASCII byte.
    let text = std::str::from_utf8(value.as_bytes()).map_err(|error| {
        StorageApiServiceError::invalid_argument(format!("{NATIVE_METADATA_HEADER} is not valid UTF-8: {error}"))
    })?;
    storage_core_util::api_types::native_metadata_from_json(text)
        .map_err(|error| StorageApiServiceError::invalid_argument(format!("{NATIVE_METADATA_HEADER}: {error}")))
}

pub fn parse_resource_info(resource_info: ResourceInfo) -> Result<(Metadata, ResourceIdentity), StatusCode> {
    let Some(resource_identity) = resource_info.resource_identity else {
        error_limited!(?resource_info, "ResourceIdentity is not present in the ResourceInfo");
        return Err(StatusCode::INTERNAL_SERVER_ERROR);
    };
    // `Metadata` is no longer `Copy` (it carries native_metadata), so move it out last
    // to keep `resource_info` intact for the error log above.
    let Some(metadata) = resource_info.metadata else {
        error_limited!("Metadata is not present in the ResourceInfo");
        return Err(StatusCode::INTERNAL_SERVER_ERROR);
    };
    Ok((metadata, resource_identity))
}

pub fn add_headers_from_resource_info(resource_info: ResourceInfo, builder: Builder) -> Result<Builder, StatusCode> {
    let (metadata, resource_identity) = parse_resource_info(resource_info)?;
    add_headers(metadata, resource_identity, builder)
}

pub fn add_headers(
    metadata: Metadata,
    resource_identity: ResourceIdentity,
    builder: Builder,
) -> Result<Builder, StatusCode> {
    Ok(builder
        .header(
            HeaderName::from_static("x-nvidia-omniverse-storage-metadata"),
            serde_json::to_string(&metadata).map_err(|e| {
                error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = resource_identity.encoded_identity, error = %e);
                StatusCode::INTERNAL_SERVER_ERROR
            })?,
        )
        .header(
            HeaderName::from_static("x-nvidia-omniverse-storage-resource-identity"),
            resource_identity.encoded_identity,
        ))
}

#[cfg(test)]
mod tests {
    use http::HeaderValue;
    use storage_core_protos::google::protobuf::value::Kind;

    use super::*;
    use crate::traits::error::StorageErrorExt;

    fn headers(value: &str) -> HeaderMap {
        let mut headers = HeaderMap::new();
        headers.insert(
            NATIVE_METADATA_HEADER,
            HeaderValue::from_str(value).expect("valid header value"),
        );
        headers
    }

    #[test]
    fn test_native_metadata_from_headers_without_the_header_is_empty() {
        let native_metadata = native_metadata_from_headers(&HeaderMap::new()).expect("no header is valid");

        assert!(native_metadata.is_empty());
    }

    #[test]
    fn test_native_metadata_from_headers_parses_a_json_object() {
        let native_metadata = native_metadata_from_headers(&headers(
            r#"{"string_value":"v","number_value":42.5,"null_value":null}"#,
        ))
        .expect("a JSON object is valid");

        assert_eq!(native_metadata.len(), 3);
        assert!(matches!(native_metadata["string_value"].kind, Some(Kind::StringValue(ref s)) if s == "v"));
        assert!(matches!(native_metadata["number_value"].kind, Some(Kind::NumberValue(n)) if n == 42.5));
        assert!(matches!(native_metadata["null_value"].kind, Some(Kind::NullValue(_))));
    }

    #[test]
    fn test_native_metadata_from_headers_accepts_non_ascii_utf8() {
        let mut headers = HeaderMap::new();
        headers.insert(
            NATIVE_METADATA_HEADER,
            HeaderValue::from_bytes("{\"author\":\"Jos\u{e9}\"}".as_bytes()).expect("valid header value"),
        );

        let native_metadata = native_metadata_from_headers(&headers).expect("UTF-8 JSON is valid");

        assert!(matches!(native_metadata["author"].kind, Some(Kind::StringValue(ref s)) if s == "Jos\u{e9}"));
    }

    #[test]
    fn test_native_metadata_from_headers_rejects_invalid_utf8_as_bad_request() {
        let mut headers = HeaderMap::new();
        headers.insert(
            NATIVE_METADATA_HEADER,
            HeaderValue::from_bytes(b"{\"author\":\"\xff\"}").expect("valid header value"),
        );

        let error = native_metadata_from_headers(&headers).expect_err("invalid UTF-8 is rejected");

        assert_eq!(error.http_status(), StatusCode::BAD_REQUEST);
    }

    #[test]
    fn test_native_metadata_from_headers_rejects_invalid_metadata_as_bad_request() {
        for value in ["{", "[]", r#"{"not_finite":NaN}"#] {
            let error = native_metadata_from_headers(&headers(value)).expect_err("invalid metadata is rejected");

            assert_eq!(error.http_status(), StatusCode::BAD_REQUEST, "{value}");
            assert_eq!(error.tonic_status().code(), tonic::Code::InvalidArgument, "{value}");
        }
    }
}

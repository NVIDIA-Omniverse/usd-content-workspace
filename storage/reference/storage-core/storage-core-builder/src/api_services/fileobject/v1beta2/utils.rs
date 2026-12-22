// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use crate::traits::fileobject::v1beta2::{Metadata, ResourceInfo};

use http::{response::Builder, HeaderName, StatusCode};

/// The response header that carries the v1beta2 etag. v1beta2 does not use the standard ETag
/// header: an HTTP ETag validates a representation, which differs between a body and a redirect
/// answer for the same instance, while this etag validates the stored instance.
pub const ETAG_HEADER: &str = "x-nvidia-omniverse-storage-etag";
use storage_core_util::error_limited;

/// Adds the response headers that describe a file object: its metadata, the ETag, the plain
/// address and, where the backend has versions, the versioned address. v1beta2 always reports a
/// strong ETag, so a response without one is an internal error rather than a header left out.
pub fn add_headers_from_resource_info(resource_info: ResourceInfo, builder: Builder) -> Result<Builder, StatusCode> {
    let Some(metadata) = resource_info.metadata else {
        error_limited!(?resource_info, "Metadata is not present in the ResourceInfo");
        return Err(StatusCode::INTERNAL_SERVER_ERROR);
    };
    if resource_info.etag.is_empty() {
        error_limited!(resource_address = %resource_info.resource_address, "ETag is not present in the ResourceInfo");
        return Err(StatusCode::INTERNAL_SERVER_ERROR);
    }
    let mut builder = add_metadata_header(&resource_info.resource_address, metadata, builder)?
        .header(HeaderName::from_static(ETAG_HEADER), resource_info.etag);
    if !resource_info.resource_address.is_empty() {
        builder = builder.header(
            HeaderName::from_static("x-nvidia-omniverse-storage-resource-address"),
            header_safe(&resource_info.resource_address),
        );
    }
    Ok(match resource_info.versioned_resource_address {
        Some(versioned) if !versioned.is_empty() => builder.header(
            HeaderName::from_static("x-nvidia-omniverse-storage-versioned-resource-address"),
            header_safe(&versioned),
        ),
        _ => builder,
    })
}

/// Percent-encodes an address for an HTTP header: the bytes a header value cannot carry (anything
/// outside visible ASCII) and `%` itself, so a client that percent-decodes the header gets back
/// exactly the address, including any percent-escapes it already held. Reserved delimiters are kept.
fn header_safe(value: &str) -> String {
    let mut encoded = String::with_capacity(value.len());
    for byte in value.bytes() {
        if byte.is_ascii_graphic() && byte != b'%' {
            encoded.push(byte as char);
        } else {
            encoded.push_str(&format!("%{byte:02X}"));
        }
    }
    encoded
}

/// Adds the metadata header. `context` names the object in the error log.
pub fn add_metadata_header(context: &str, metadata: Metadata, builder: Builder) -> Result<Builder, StatusCode> {
    Ok(builder.header(
        HeaderName::from_static("x-nvidia-omniverse-storage-metadata"),
        serde_json::to_string(&metadata).map_err(|e| {
            error_limited!(code = %StatusCode::INTERNAL_SERVER_ERROR, context = context, error = %e);
            StatusCode::INTERNAL_SERVER_ERROR
        })?,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn resource_info(resource_address: &str, versioned: Option<&str>, etag: &str) -> ResourceInfo {
        ResourceInfo {
            metadata: Some(Metadata::default()),
            resource_address: resource_address.to_string(),
            versioned_resource_address: versioned.map(str::to_string),
            etag: etag.to_string(),
        }
    }

    #[test]
    fn address_and_etag_become_headers() {
        let response = add_headers_from_resource_info(
            resource_info("https://host/blob", Some("https://host/blob?version-id=v1"), "\"e1\""),
            http::Response::builder(),
        )
        .unwrap()
        .body(())
        .unwrap();
        let headers = response.headers();
        assert_eq!(headers[ETAG_HEADER], "\"e1\"");
        assert!(!headers.contains_key(http::header::ETAG));
        assert_eq!(
            headers["x-nvidia-omniverse-storage-resource-address"],
            "https://host/blob"
        );
        assert_eq!(
            headers["x-nvidia-omniverse-storage-versioned-resource-address"],
            "https://host/blob?version-id=v1"
        );
    }

    #[test]
    fn missing_etag_is_an_internal_error() {
        let result =
            add_headers_from_resource_info(resource_info("https://host/blob", None, ""), http::Response::builder());
        assert_eq!(result.err(), Some(StatusCode::INTERNAL_SERVER_ERROR));
    }

    #[test]
    fn unversioned_object_has_no_versioned_address_header() {
        let response = add_headers_from_resource_info(
            resource_info("https://host/blob", None, "\"e1\""),
            http::Response::builder(),
        )
        .unwrap()
        .body(())
        .unwrap();
        assert!(!response
            .headers()
            .contains_key("x-nvidia-omniverse-storage-versioned-resource-address"));
    }

    #[test]
    fn non_ascii_address_is_percent_encoded() {
        let response = add_headers_from_resource_info(
            resource_info("https://host/caf\u{e9} file", None, "\"e1\""),
            http::Response::builder(),
        )
        .unwrap()
        .body(())
        .unwrap();
        assert_eq!(
            response.headers()["x-nvidia-omniverse-storage-resource-address"],
            "https://host/caf%C3%A9%20file"
        );
    }

    #[test]
    fn existing_percent_escapes_survive_a_decode() {
        let versioned = "https://host/blob?version-id=2026-10-26T17%3A31%3A01Z";
        let response = add_headers_from_resource_info(
            resource_info("https://host/blob", Some(versioned), "\"e1\""),
            http::Response::builder(),
        )
        .unwrap()
        .body(())
        .unwrap();
        let header = response.headers()["x-nvidia-omniverse-storage-versioned-resource-address"]
            .to_str()
            .unwrap();
        assert_eq!(header, "https://host/blob?version-id=2026-10-26T17%253A31%253A01Z");
        let decoded: String = url::form_urlencoded::parse(format!("a={}", header.replace('+', "%2B")).as_bytes())
            .next()
            .unwrap()
            .1
            .into_owned();
        assert_eq!(decoded, versioned);
    }
}

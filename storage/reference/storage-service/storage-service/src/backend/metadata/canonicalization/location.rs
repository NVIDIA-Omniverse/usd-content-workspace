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

use fluent_uri::{
    component::{Authority, Scheme},
    pct_enc::{
        encoder::{Path, Query},
        DecodedChunk, EStr, Encoder,
    },
    Uri,
};
use percent_encoding::{percent_encode, AsciiSet};
use snafu::{ensure, ResultExt};
use url_escape::{PATH, QUERY};

use crate::backend::metadata::{
    canonicalization::{error::canonicalization_error, CanonicalizationError},
    ContentAtResourceAddress, LegacyResourceUriHint, ResourceEtag, ResourceLocation,
};

const QUERY_PARAMETER_ETAG: &str = "etag";
const QUERY_PARAMETER_VERSION_ID: &str = "version-id";
// These WHATWG-based sets leave some characters that RFC 3986 disallows unencoded, matching the keys stored by releases
// 1.2.5 and 1.2.6.
const PATH_ENCODE_SET: AsciiSet = PATH.add(b'%');
const QUERY_PARAM_ENCODE_SET: AsciiSet = QUERY.add(b'%').add(b'&').add(b'=').add(b'+');

/// Canonicalizes a resource location and populates its legacy resource URI resolution hint.
pub fn canonicalize(location: &ResourceLocation) -> Result<ResourceLocation, CanonicalizationError> {
    match location {
        ResourceLocation::ResourceAddress(address, hint) => {
            debug_assert!(hint.is_none());

            canonicalize_resource_address(address)
        },
        ResourceLocation::ResourceIdentity(identity) => canonicalize_resource_identity(identity),
        ResourceLocation::FolderAddress(address, hint) => {
            debug_assert!(hint.is_none());

            canonicalize_folder_address(address)
        },
        ResourceLocation::ContentAtResourceAddress(content, hint) => {
            debug_assert!(hint.is_none());

            canonicalize_content_at_resource_address(&content.resource_address, &content.resource_etag)
        },
    }
}

struct UriComponents<'a> {
    scheme: &'a Scheme,
    authority: Authority<'a>,
    path: UriPath<'a>,
    version_id: Option<&'a EStr<Query>>,
    etag: Option<UriETag<'a>>,
}

#[derive(Clone, Copy)]
enum UriPath<'a> {
    Complete(&'a EStr<Path>),
    NeedsTrailingSlash(&'a EStr<Path>),
}

#[derive(Clone, Copy)]
enum UriETag<'a> {
    Encoded(&'a EStr<Query>),
    Decoded(&'a str),
}

#[derive(Clone, Copy)]
enum VersionIdPolicy {
    Allowed,
    Ignore,
}

#[derive(Clone, Copy)]
enum ETagPolicy {
    Required,
    Ignore,
}

#[derive(Clone, Copy)]
enum PathPolicy {
    /// Reject an empty path and keep any other path as is.
    NonEmpty,
    /// Append a trailing slash to a path without one, including an empty path.
    TrailingSlash,
}

/// Canonicalizes a resource address and populates its legacy resource URI lookup hint.
///
/// - `<scheme>://<host>/<path>`
///   - Resource address: `<scheme>://<host>/<path>`
///   - Hint: `<scheme>://<host>/<path>`
/// - `<scheme>://<host>/<path>?version-id=<version-id>`
///   - Resource address: `<scheme>://<host>/<path>?version-id=<version-id>`
///   - Hint: none
/// - `<scheme>://<host>/<path>?etag=<etag>`
///   - Resource address: `<scheme>://<host>/<path>`
///   - Hint: `<scheme>://<host>/<path>`
/// - `<scheme>://<host>/<path>?version-id=<version-id>&etag=<etag>`
///   - Resource address: `<scheme>://<host>/<path>?version-id=<version-id>`
///   - Hint: none
fn canonicalize_resource_address(address: &str) -> Result<ResourceLocation, CanonicalizationError> {
    let components = split_uri(
        address,
        VersionIdPolicy::Allowed,
        ETagPolicy::Ignore,
        PathPolicy::NonEmpty,
    )?;

    let canonical_uri = join_uri(&components);
    // Release 1.2.5 stored a versioned resource address under the plain one, which this release keeps apart.
    let hint = components
        .version_id
        .is_none()
        .then(|| LegacyResourceUriHint(canonical_uri.clone()));

    Ok(ResourceLocation::ResourceAddress(canonical_uri, hint))
}

/// Canonicalizes a resource identity into the content at its resource address and populates its legacy resource URI
/// lookup hint.
///
/// - `<scheme>://<host>/<path>?etag=<etag>`
///   - Resource address: `<scheme>://<host>/<path>`
///   - Resource etag: `<etag>`
///   - Hint: `<scheme>://<host>/<path>?etag=<etag>`
/// - `<scheme>://<host>/<path>?version-id=<version-id>&etag=<etag>`
///   - Resource address: `<scheme>://<host>/<path>?version-id=<version-id>`
///   - Resource etag: `<etag>`
///   - Hint: `<scheme>://<host>/<path>?etag=<etag>`
fn canonicalize_resource_identity(identity: &str) -> Result<ResourceLocation, CanonicalizationError> {
    let components = split_uri(
        identity,
        VersionIdPolicy::Allowed,
        ETagPolicy::Required,
        PathPolicy::NonEmpty,
    )?;
    let Some(UriETag::Encoded(etag)) = components.etag else {
        unreachable!("split_uri yields an encoded etag and rejects a uri without one when the etag is required");
    };
    let resource_etag = etag
        .decode()
        .to_string()
        .map_err(|_| canonicalization_error::ResourceEtagInvalid.build())?
        .into_owned();

    let resource_uri = join_uri(&UriComponents {
        scheme: components.scheme,
        authority: components.authority,
        path: components.path,
        version_id: components.version_id,
        etag: None,
    });
    let hint_uri = join_uri(&UriComponents {
        scheme: components.scheme,
        authority: components.authority,
        path: components.path,
        version_id: None,
        etag: components.etag,
    });

    Ok(ResourceLocation::ContentAtResourceAddress(
        ContentAtResourceAddress {
            resource_address: resource_uri,
            resource_etag: resource_etag.into(),
        },
        Some(LegacyResourceUriHint(hint_uri)),
    ))
}

/// Canonicalizes a folder address and populates its legacy resource URI lookup hint.
///
/// - `<scheme>://<host>/<path>`
///   - Folder address: `<scheme>://<host>/<path>/`
///   - Hint: `<scheme>://<host>/<path>/`
/// - `<scheme>://<host>/<path>/`
///   - Folder address: `<scheme>://<host>/<path>/`
///   - Hint: `<scheme>://<host>/<path>/`
/// - `<scheme>://<host>/<path>/?version-id=<version-id>&etag=<etag>`
///   - Folder address: `<scheme>://<host>/<path>/`
///   - Hint: `<scheme>://<host>/<path>/`
fn canonicalize_folder_address(address: &str) -> Result<ResourceLocation, CanonicalizationError> {
    let components = split_uri(
        address,
        VersionIdPolicy::Ignore,
        ETagPolicy::Ignore,
        PathPolicy::TrailingSlash,
    )?;

    let canonical_uri = join_uri(&components);
    let hint = LegacyResourceUriHint(canonical_uri.clone());

    Ok(ResourceLocation::FolderAddress(canonical_uri, Some(hint)))
}

/// Canonicalizes the content at a resource address and populates its legacy resource URI lookup hint.
///
/// - Resource address `<scheme>://<host>/<path>`, resource etag `<etag>`
///   - Resource address: `<scheme>://<host>/<path>`
///   - Resource etag: `<etag>`
///   - Hint: `<scheme>://<host>/<path>?etag=<etag>`
/// - Resource address `<scheme>://<host>/<path>?version-id=<version-id>`, resource etag `<etag>`
///   - Resource address: `<scheme>://<host>/<path>?version-id=<version-id>`
///   - Resource etag: `<etag>`
///   - Hint: `<scheme>://<host>/<path>?etag=<etag>`
fn canonicalize_content_at_resource_address(
    resource_address: &str,
    resource_etag: &ResourceEtag,
) -> Result<ResourceLocation, CanonicalizationError> {
    let components = split_uri(
        resource_address,
        VersionIdPolicy::Allowed,
        ETagPolicy::Ignore,
        PathPolicy::NonEmpty,
    )?;

    let resource_uri = join_uri(&components);
    let hint_uri = join_uri(&UriComponents {
        scheme: components.scheme,
        authority: components.authority,
        path: components.path,
        version_id: None,
        etag: Some(UriETag::Decoded(resource_etag.as_str())),
    });

    Ok(ResourceLocation::ContentAtResourceAddress(
        ContentAtResourceAddress {
            resource_address: resource_uri,
            resource_etag: resource_etag.clone(),
        },
        Some(LegacyResourceUriHint(hint_uri)),
    ))
}

// TODO: add an option to reject unknown query parameters, as well as the version ID and etag ones.
fn split_uri(
    uri: &str,
    version_id_policy: VersionIdPolicy,
    etag_policy: ETagPolicy,
    path_policy: PathPolicy,
) -> Result<UriComponents<'_>, CanonicalizationError> {
    use canonicalization_error::*;

    let uri = Uri::parse(uri).context(ResourceUriInvalid)?;
    let authority = uri.authority().ok_or_else(|| AuthorityMissing.build())?;
    if authority.has_userinfo() {
        return UnexpectedUserInfo.fail();
    }

    let path = uri.path();
    let path = match path_policy {
        PathPolicy::NonEmpty if path.is_empty() => return PathMissing.fail(),
        PathPolicy::NonEmpty => UriPath::Complete(path),
        PathPolicy::TrailingSlash => {
            let path_str = path.as_str();
            let has_trailing_slash = path_str.ends_with('/')
                || path_str
                    .get(path_str.len().saturating_sub(3)..)
                    .is_some_and(|suffix| suffix.eq_ignore_ascii_case("%2f"));

            if has_trailing_slash {
                UriPath::Complete(path)
            } else {
                UriPath::NeedsTrailingSlash(path)
            }
        },
    };

    let mut version_id = None;
    let mut etag = None;
    for parameter in uri.query().into_iter().flat_map(|query| query.split('&')) {
        let (key, value) = parameter.split_once('=').unwrap_or((parameter, EStr::EMPTY));
        if key == QUERY_PARAMETER_VERSION_ID {
            if matches!(version_id_policy, VersionIdPolicy::Ignore) || version_id.is_some() {
                continue;
            }

            ensure!(!value.is_empty(), VersionIdEmpty);
            version_id = Some(value);
        } else if key == QUERY_PARAMETER_ETAG {
            if matches!(etag_policy, ETagPolicy::Ignore) || etag.is_some() {
                continue;
            }

            ensure!(!value.is_empty(), ETagEmpty);
            etag = Some(UriETag::Encoded(value));
        }
    }

    if matches!(etag_policy, ETagPolicy::Required) && etag.is_none() {
        return ETagMissing.fail();
    }

    Ok(UriComponents {
        scheme: uri.scheme(),
        authority,
        path,
        version_id,
        etag,
    })
}

fn join_uri(components: &UriComponents<'_>) -> String {
    let mut buffer = Vec::new();
    buffer.extend(components.scheme.as_str().bytes().map(|b| b.to_ascii_lowercase()));
    buffer.extend_from_slice(b"://");
    buffer.extend(components.authority.as_str().bytes().map(|b| b.to_ascii_lowercase()));

    match components.path {
        UriPath::Complete(path) => append_encoded(&mut buffer, path, &PATH_ENCODE_SET),
        UriPath::NeedsTrailingSlash(path) => {
            append_encoded(&mut buffer, path, &PATH_ENCODE_SET);
            buffer.push(b'/');
        },
    }

    let mut query_separator = b'?';
    if let Some(version_id) = components.version_id {
        buffer.push(query_separator);
        buffer.extend_from_slice(QUERY_PARAMETER_VERSION_ID.as_bytes());
        buffer.push(b'=');
        append_encoded(&mut buffer, version_id, &QUERY_PARAM_ENCODE_SET);
        query_separator = b'&';
    }

    if let Some(etag) = components.etag {
        buffer.push(query_separator);
        buffer.extend_from_slice(QUERY_PARAMETER_ETAG.as_bytes());
        buffer.push(b'=');
        match etag {
            UriETag::Encoded(etag) => append_encoded(&mut buffer, etag, &QUERY_PARAM_ENCODE_SET),
            UriETag::Decoded(etag) => {
                for encoded in percent_encode(etag.as_bytes(), &QUERY_PARAM_ENCODE_SET) {
                    buffer.extend_from_slice(encoded.as_bytes());
                }
            },
        }
    }

    debug_assert!(buffer.is_ascii());

    unsafe { String::from_utf8_unchecked(buffer) }
}

fn append_encoded<E: Encoder>(dst: &mut Vec<u8>, value: &EStr<E>, encode_set: &'static AsciiSet) {
    for chunk in value.decode() {
        let bytes = match chunk {
            DecodedChunk::PctDecoded(ref byte) => std::slice::from_ref(byte),
            DecodedChunk::Unencoded(chunk) => chunk.as_bytes(),
        };
        for encoded in percent_encode(bytes, encode_set) {
            dst.extend_from_slice(encoded.as_bytes());
        }
    }
}

#[cfg(test)]
mod tests {
    use rstest::rstest;

    use crate::backend::metadata::{ContentAtResourceAddress, LegacyResourceUriHint, ResourceLocation};

    #[rstest]
    #[case::address(
        address("https://localhost/a"),
        address_with_hint("https://localhost/a", "https://localhost/a")
    )]
    #[case::address_with_trailing_slash(
        address("https://localhost/a/"),
        address_with_hint("https://localhost/a/", "https://localhost/a/")
    )]
    #[case::address_to_canonicalize(
        address("HTTPS://LocalHost/a%2fb?download=1"),
        address_with_hint("https://localhost/a/b", "https://localhost/a/b")
    )]
    #[case::versioned_address(
        address("https://localhost/a?version-id=v1"),
        address_without_hint("https://localhost/a?version-id=v1")
    )]
    #[case::address_with_plus_in_path(
        address("https://localhost/a+b%2B"),
        address_with_hint("https://localhost/a+b+", "https://localhost/a+b+")
    )]
    #[case::versioned_address_with_plus(
        address("https://localhost/a?version-id=v+1%2B"),
        address_without_hint("https://localhost/a?version-id=v%2B1%2B")
    )]
    #[case::etag_address(
        address("https://localhost/a?etag=%22e0%22"),
        address_with_hint("https://localhost/a", "https://localhost/a")
    )]
    #[case::address_with_empty_etag(
        address("https://localhost/a?etag="),
        address_with_hint("https://localhost/a", "https://localhost/a")
    )]
    #[case::versioned_etag_address(
        address("https://localhost/a?etag=%22e0%22&version-id=v1"),
        address_without_hint("https://localhost/a?version-id=v1")
    )]
    #[case::identity(
        identity("https://localhost/a?etag=%22e0%22"),
        content_with_hint("https://localhost/a", "\"e0\"", "https://localhost/a?etag=%22e0%22")
    )]
    #[case::versioned_identity(
        identity("https://localhost/a?etag=%22e0%22&version-id=v1"),
        content_with_hint("https://localhost/a?version-id=v1", "\"e0\"", "https://localhost/a?etag=%22e0%22")
    )]
    #[case::identity_with_reserved_characters(
        identity("https://localhost/a?etag=%22e%26%3D+%2B%22&version-id=v%261+x"),
        content_with_hint(
            "https://localhost/a?version-id=v%261%2Bx",
            "\"e&=++\"",
            "https://localhost/a?etag=%22e%26%3D%2B%2B%22"
        )
    )]
    #[case::content(
        content("https://localhost/a", "\"e0\""),
        content_with_hint("https://localhost/a", "\"e0\"", "https://localhost/a?etag=%22e0%22")
    )]
    #[case::content_with_plus(
        content("https://localhost/a", "\"e+0\""),
        content_with_hint("https://localhost/a", "\"e+0\"", "https://localhost/a?etag=%22e%2B0%22")
    )]
    #[case::content_with_characters_outside_the_query(
        content("https://localhost/a", "\"[]\\^`{|}\""),
        content_with_hint("https://localhost/a", "\"[]\\^`{|}\"", "https://localhost/a?etag=%22[]\\^`{|}%22")
    )]
    #[case::identity_with_characters_outside_the_query(
        identity("https://localhost/a?version-id=v%7B1&etag=%22e%7C%5E%22"),
        content_with_hint(
            "https://localhost/a?version-id=v{1",
            "\"e|^\"",
            "https://localhost/a?etag=%22e|^%22"
        )
    )]
    #[case::versioned_content(
        content("https://localhost/a?version-id=v1", "\"e0\""),
        content_with_hint("https://localhost/a?version-id=v1", "\"e0\"", "https://localhost/a?etag=%22e0%22")
    )]
    #[case::etag_content(
        content("https://localhost/a?etag=%22e1%22", "\"e0\""),
        content_with_hint("https://localhost/a", "\"e0\"", "https://localhost/a?etag=%22e0%22")
    )]
    #[case::folder(
        folder("https://localhost/a"),
        folder_with_hint("https://localhost/a/", "https://localhost/a/")
    )]
    #[case::folder_with_trailing_slash(
        folder("https://localhost/a/?version-id=v1"),
        folder_with_hint("https://localhost/a/", "https://localhost/a/")
    )]
    #[case::folder_with_empty_version_id_and_etag(
        folder("https://localhost/a/?version-id=&etag="),
        folder_with_hint("https://localhost/a/", "https://localhost/a/")
    )]
    #[case::address_at_root(
        address("https://localhost/"),
        address_with_hint("https://localhost/", "https://localhost/")
    )]
    #[case::identity_at_root(
        identity("https://localhost/?etag=%22e0%22"),
        content_with_hint("https://localhost/", "\"e0\"", "https://localhost/?etag=%22e0%22")
    )]
    #[case::content_at_root(
        content("https://localhost/", "\"e0\""),
        content_with_hint("https://localhost/", "\"e0\"", "https://localhost/?etag=%22e0%22")
    )]
    #[case::folder_with_empty_path(
        folder("https://localhost"),
        folder_with_hint("https://localhost/", "https://localhost/")
    )]
    #[case::folder_with_empty_path_and_query(
        folder("https://localhost?version-id=v1"),
        folder_with_hint("https://localhost/", "https://localhost/")
    )]
    #[case::folder_with_empty_path_and_fragment(
        folder("https://localhost#f"),
        folder_with_hint("https://localhost/", "https://localhost/")
    )]
    fn test_canonical_location_follows_the_mapping_of_every_location_kind(
        #[case] value: ResourceLocation,
        #[case] expected: ResourceLocation,
    ) {
        assert_eq!(canonical(value), expected);
    }

    #[rstest]
    #[case::address(address("https://localhost"))]
    #[case::address_with_query(address("https://localhost?x=1"))]
    #[case::address_with_fragment(address("https://localhost#f"))]
    #[case::versioned_address(address("https://localhost?version-id=v1"))]
    #[case::identity(identity("https://localhost?etag=%22e0%22"))]
    #[case::versioned_identity(identity("https://localhost?etag=%22e0%22&version-id=v1"))]
    #[case::content(content("https://localhost", "\"e0\""))]
    #[case::versioned_content(content("https://localhost?version-id=v1", "\"e0\""))]
    fn test_canonicalize_empty_path_is_rejected(#[case] value: ResourceLocation) {
        use super::CanonicalizationError;

        let error = super::canonicalize(&value).unwrap_err();

        assert!(matches!(error, CanonicalizationError::PathMissing { .. }));
    }

    #[rstest]
    #[case::address(address("https://localhost/a?version-id="))]
    #[case::address_without_value(address("https://localhost/a?version-id"))]
    #[case::address_with_empty_first_occurrence(address("https://localhost/a?version-id=&version-id=v1"))]
    #[case::identity(identity("https://localhost/a?etag=%22e0%22&version-id="))]
    #[case::content(content("https://localhost/a?version-id=", "\"e0\""))]
    fn test_canonicalize_empty_version_id_is_rejected(#[case] value: ResourceLocation) {
        use super::CanonicalizationError;

        let error = super::canonicalize(&value).unwrap_err();

        assert!(matches!(error, CanonicalizationError::VersionIdEmpty { .. }));
    }

    #[rstest]
    #[case::identity("https://localhost/a?etag=")]
    #[case::identity_without_value("https://localhost/a?etag")]
    #[case::identity_with_empty_first_occurrence("https://localhost/a?etag=&etag=%22e0%22")]
    #[case::versioned_identity("https://localhost/a?version-id=v1&etag=")]
    fn test_canonicalize_identity_with_empty_etag_is_rejected(#[case] uri: &str) {
        use super::CanonicalizationError;

        let error = super::canonicalize(&identity(uri)).unwrap_err();

        assert!(matches!(error, CanonicalizationError::ETagEmpty { .. }));
    }

    #[rstest]
    #[case::plain(
        "https://localhost/a?etag=%22e0%22",
        content_with_hint("https://localhost/a", "\"e0\"", "https://localhost/a?etag=%22e0%22")
    )]
    #[case::versioned(
        "HTTPS://LocalHost/a?download=1&etag=%22e0%22&version-id=v1",
        content_with_hint("https://localhost/a?version-id=v1", "\"e0\"", "https://localhost/a?etag=%22e0%22")
    )]
    #[case::unquoted_etag(
        "https://localhost/a?etag=abcd",
        content_with_hint("https://localhost/a", "abcd", "https://localhost/a?etag=abcd")
    )]
    fn test_resource_identity_is_rewritten_to_the_content_at_its_address(
        #[case] uri: &str,
        #[case] expected: ResourceLocation,
    ) {
        assert_eq!(canonical(identity(uri)), expected);
    }

    #[rstest]
    #[case::not_utf8("https://localhost/a?etag=%FF")]
    #[case::missing_etag("https://localhost/a?version-id=v1")]
    fn test_canonicalize_identity_with_invalid_etag_is_rejected(#[case] uri: &str) {
        assert!(super::canonicalize(&identity(uri)).is_err());
    }

    /// The hint of an identity is its address with only its etag.
    #[rstest]
    #[case(
        "https://myhost.mydomain/path/../?etag=a+b",
        "https://myhost.mydomain/path/../?etag=a%2Bb"
    )]
    #[case(
        "https://myhost.mydomain/path+segment/?etag=+++a+b++%20%2b",
        "https://myhost.mydomain/path+segment/?etag=%2B%2B%2Ba%2Bb%2B%2B%20%2B"
    )]
    #[case("https://localhost/a?etag=%21+%21", "https://localhost/a?etag=!%2B!")]
    #[case("https://localhost/a?etag=+%21+%21", "https://localhost/a?etag=%2B!%2B!")]
    #[case(
        "HTTPS://LOCALHOST/a%2Fb?version-id=v1&etag=%22a%26b%22",
        "https://localhost/a/b?etag=%22a%26b%22"
    )]
    #[case("https://localhost/?etag=e", "https://localhost/?etag=e")]
    fn test_hint_of_an_identity_is_its_address_with_its_etag(#[case] uri: &str, #[case] hint: &str) {
        let value = canonical(identity(uri));

        assert_eq!(
            value.legacy_resource_uri_hint().map(LegacyResourceUriHint::as_str),
            Some(hint)
        );
    }

    /// The v1beta resource identity of a content is the content at the resource address that the identity names: the
    /// versioned address for a version, and the plain address otherwise.
    #[rstest]
    #[case::plain("https://localhost/a", "\"e0\"", "https://localhost/a?etag=%22e0%22")]
    #[case::reserved_characters("https://localhost/a", "\"a&b+c=\"", "https://localhost/a?etag=%22a%26b%2Bc%3D%22")]
    #[case::plus("https://localhost/a", "\"a+b\"", "https://localhost/a?etag=%22a+b%22")]
    #[case::versioned(
        "https://localhost/a?version-id=v1",
        "\"e0\"",
        "https://localhost/a?version-id=v1&etag=%22e0%22"
    )]
    fn test_content_at_address_is_the_location_of_the_resource_identity(
        #[case] address: &str,
        #[case] etag: &str,
        #[case] identity_uri: &str,
    ) {
        assert_eq!(canonical(content(address, etag)), canonical(identity(identity_uri)));
    }

    fn address(uri: &str) -> ResourceLocation {
        ResourceLocation::ResourceAddress(uri.to_owned(), None)
    }

    fn address_with_hint(uri: &str, hint: &str) -> ResourceLocation {
        ResourceLocation::ResourceAddress(uri.to_owned(), Some(LegacyResourceUriHint(hint.to_owned())))
    }

    fn address_without_hint(uri: &str) -> ResourceLocation {
        ResourceLocation::ResourceAddress(uri.to_owned(), None)
    }

    fn canonical(value: ResourceLocation) -> ResourceLocation {
        super::canonicalize(&value).unwrap()
    }

    fn identity(uri: &str) -> ResourceLocation {
        ResourceLocation::ResourceIdentity(uri.to_owned())
    }

    fn folder(uri: &str) -> ResourceLocation {
        ResourceLocation::FolderAddress(uri.to_owned(), None)
    }

    fn folder_with_hint(uri: &str, hint: &str) -> ResourceLocation {
        ResourceLocation::FolderAddress(uri.to_owned(), Some(LegacyResourceUriHint(hint.to_owned())))
    }

    fn content(uri: &str, etag: &str) -> ResourceLocation {
        ResourceLocation::ContentAtResourceAddress(
            ContentAtResourceAddress {
                resource_address: uri.to_owned(),
                resource_etag: etag.to_owned().into(),
            },
            None,
        )
    }

    fn content_with_hint(uri: &str, etag: &str, hint: &str) -> ResourceLocation {
        ResourceLocation::ContentAtResourceAddress(
            ContentAtResourceAddress {
                resource_address: uri.to_owned(),
                resource_etag: etag.to_owned().into(),
            },
            Some(LegacyResourceUriHint(hint.to_owned())),
        )
    }
}

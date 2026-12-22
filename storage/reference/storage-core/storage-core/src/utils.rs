// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use storage_core_util::observability::metrics::{self, UIntCounter};
use storage_core_util::warn_limited;

metrics::metric_base!(
    static RATE_LIMIT_COUNTER_BASE: UIntCounter,
    name = "sdk.rate_limit",
    description = "Number of rate-limit (429/503) responses from the storage backend",
    { sdk_operation, storage_backend, pod_name, pkg_version }
);

pub fn rate_limit_counter_base() -> &'static UIntCounter {
    &RATE_LIMIT_COUNTER_BASE
}

/// Environment variable naming the UCC proxy that the S3 and Azure backends send their traffic through.
pub const UCC_PROXY_ENV: &str = "UCC_PROXY";

/// Environment variable that controls TLS server verification on the UCC proxy path.
pub const UCC_PROXY_SSL_VERIFYCERT_ENV: &str = "UCC_PROXY_SSL_VERIFYCERT";

/// The only `UCC_PROXY_SSL_VERIFYCERT` value that turns TLS server verification off.
pub const UCC_PROXY_SSL_VERIFYCERT_INSECURE: &str = "insecure";

/// Decides whether TLS server certificates and hostnames are verified on the UCC proxy path,
/// given the value of `UCC_PROXY_SSL_VERIFYCERT` (`None` when it is unset or not valid UTF-8).
///
/// Verification is turned off only for the exact value `insecure`. Every other value, including
/// `false`, `0` and an unset variable, keeps verification on, so a typo or a generic boolean can
/// never disable it.
pub fn ucc_proxy_verify_certs(verifycert: Option<&str>) -> bool {
    verifycert != Some(UCC_PROXY_SSL_VERIFYCERT_INSECURE)
}

/// Reads `UCC_PROXY_SSL_VERIFYCERT` and decides whether the backend's connection through the UCC
/// proxy at `proxy_address` verifies TLS server certificates and hostnames (see
/// [`ucc_proxy_verify_certs`]). Logs a warning when verification is turned off, and when a value
/// that used to turn it off (`false`, `0`) is set, since that value now keeps verification on.
pub fn ucc_proxy_tls_verification(proxy_address: &str) -> bool {
    let verifycert = std::env::var(UCC_PROXY_SSL_VERIFYCERT_ENV).ok();
    let verify_certs = ucc_proxy_verify_certs(verifycert.as_deref());
    if !verify_certs {
        warn_limited!(
            proxy = proxy_address,
            "{UCC_PROXY_SSL_VERIFYCERT_ENV}={UCC_PROXY_SSL_VERIFYCERT_INSECURE}: TLS certificate and hostname \
             verification is disabled for connections through the UCC proxy; use this only with a local test proxy"
        );
    } else if let Some(value) = verifycert
        .as_deref()
        .filter(|v| v.eq_ignore_ascii_case("false") || *v == "0")
    {
        warn_limited!(
            proxy = proxy_address,
            "{UCC_PROXY_SSL_VERIFYCERT_ENV}={value} no longer disables TLS verification for the UCC proxy; \
             verification stays on. Set it to {UCC_PROXY_SSL_VERIFYCERT_INSECURE} to disable verification \
             for a local test proxy"
        );
    }
    verify_certs
}

/// Returns the etag a v1beta2 conditional names, or `None` when the caller left it unset.
///
/// The v1beta2 API treats an explicitly empty etag as a caller error rather than as "no
/// condition", so an empty value is rejected with a message naming `field`.
#[cfg(any(feature = "s3", feature = "azure"))]
pub(crate) fn etag_condition<'a>(field: &str, value: Option<&'a str>) -> Result<Option<&'a str>, String> {
    match value {
        Some("") => Err(format!("{field} must not be empty; omit it to impose no condition")),
        other => Ok(other),
    }
}

/// What a v1beta2 conditional (`if_match_etag`) operation fails with when nothing is at the
/// address. The API answers FAILED_PRECONDITION "including when nothing is there at all": an etag
/// cannot match an object that does not exist. Any other error, and a NotFound on an
/// unconditional operation, passes through unchanged.
#[cfg(any(feature = "s3", feature = "azure"))]
pub(crate) fn missing_fails_condition(
    conditional: bool,
    error: storage_core_builder::traits::StorageError,
    precondition_failed: fn() -> storage_core_builder::traits::StorageError,
) -> storage_core_builder::traits::StorageError {
    if conditional && error.tonic_status().code() == tonic::Code::NotFound {
        precondition_failed()
    } else {
        error
    }
}

/// [`missing_fails_condition`] applied to every error of a response stream, for an object that
/// disappears after the call returned its first message.
#[cfg(any(feature = "s3", feature = "azure"))]
pub(crate) fn stream_missing_fails_condition<T: Send + 'static>(
    conditional: bool,
    stream: storage_core_builder::traits::BoxStream<T>,
    precondition_failed: fn() -> storage_core_builder::traits::StorageError,
) -> storage_core_builder::traits::BoxStream<T> {
    use futures::StreamExt;
    if !conditional {
        return stream;
    }
    Box::pin(stream.map(move |item| item.map_err(|error| missing_fails_condition(true, error, precondition_failed))))
}

/// The etag a v1beta2 Read, Stat or Copy source pins through its address
/// (`<address>?etag=<etag>`, as a caller may pass on storage without versions), together with
/// the caller's own `if_match` etag: the one etag the operation must match, and whether it came
/// from the address. Both naming different etags can never match.
#[cfg(any(feature = "s3", feature = "azure"))]
pub(crate) fn pinned_or_conditional_etag(
    address: &str,
    if_match: Option<&str>,
) -> Result<(Option<String>, bool), &'static str> {
    use storage_core_util::api_types::{pinned_etag, v1beta2::strong_etag};
    let Some(pinned) = pinned_etag(address) else {
        return Ok((if_match.map(str::to_string), false));
    };
    // The address carries a strong etag, as v1beta2 reports it; compare in that form.
    let pinned = strong_etag(&pinned, address).unwrap_or(pinned);
    match if_match {
        Some(etag) if strong_etag(etag, address).as_deref().unwrap_or(etag) != pinned => {
            Err("if_match etag differs from the etag the versioned address names")
        },
        _ => Ok((Some(pinned), true)),
    }
}

/// Fails with `not_found` when `address` is an etag-versioned address (`<address>?etag=<etag>`)
/// and the object's current etag is another one: the address no longer names an instance.
#[cfg(any(feature = "s3", feature = "azure"))]
pub(crate) fn check_pinned_etag(
    address: &str,
    current_etag: &str,
    not_found: fn() -> storage_core_builder::traits::StorageError,
) -> storage_core_builder::traits::Result<()> {
    use storage_core_util::api_types::{pinned_etag, v1beta2::strong_etag};
    let Some(pinned) = pinned_etag(address) else {
        return Ok(());
    };
    let pinned = strong_etag(&pinned, address).unwrap_or(pinned);
    if strong_etag(current_etag, address).ok().as_deref() != Some(pinned.as_str()) {
        return Err(not_found());
    }
    Ok(())
}

/// The etag of the instance `info` describes, to compare with an etag-versioned address. A
/// `ResourceInfo` resolved from a v1alpha or v1beta one (the stat a cache layer such as the list
/// cache injects into a ReadFromAddress) carries the etag only inside its encoded identity
/// (`<address>?etag=<etag>[&version-id=<id>]`), not in `etag`.
#[cfg(any(feature = "s3", feature = "azure"))]
pub(crate) fn instance_etag(info: &storage_core_util::api_types::ResourceInfo) -> String {
    if !info.etag.is_empty() {
        return info.etag.clone();
    }
    url::Url::parse(&info.encoded_identity)
        .ok()
        .and_then(|identity| {
            identity
                .query_pairs()
                .find(|(name, _)| name.eq_ignore_ascii_case("etag"))
                .map(|(_, etag)| etag.into_owned())
        })
        .unwrap_or_default()
}

/// What a Read, Stat or Copy of an etag-versioned address fails with once the object no longer
/// has that etag: the address names no instance any more, so the precondition failure an etag
/// mismatch reports elsewhere is NOT_FOUND here. Every other error passes through.
#[cfg(any(feature = "s3", feature = "azure"))]
pub(crate) fn mismatch_is_missing(
    pinned: bool,
    error: storage_core_builder::traits::StorageError,
    not_found: fn() -> storage_core_builder::traits::StorageError,
) -> storage_core_builder::traits::StorageError {
    if pinned && error.tonic_status().code() == tonic::Code::FailedPrecondition {
        not_found()
    } else {
        error
    }
}

/// [`mismatch_is_missing`] applied to every error of a response stream.
#[cfg(any(feature = "s3", feature = "azure"))]
pub(crate) fn stream_mismatch_is_missing<T: Send + 'static>(
    pinned: bool,
    stream: storage_core_builder::traits::BoxStream<T>,
    not_found: fn() -> storage_core_builder::traits::StorageError,
) -> storage_core_builder::traits::BoxStream<T> {
    use futures::StreamExt;
    if !pinned {
        return stream;
    }
    Box::pin(stream.map(move |item| item.map_err(|error| mismatch_is_missing(true, error, not_found))))
}

/// Flattens a response stream whose items are built by a fallible conversion, such as the
/// v1beta2 `ResourceInfo`, which fails when the backend reports no strong ETag.
#[cfg(any(feature = "s3", feature = "azure"))]
pub(crate) fn flatten_fallible<T: Send + 'static>(
    stream: storage_core_builder::traits::BoxStream<storage_core_builder::traits::Result<T>>,
) -> storage_core_builder::traits::BoxStream<T> {
    use futures::StreamExt;
    Box::pin(stream.map(|item| item.and_then(|item| item)))
}

#[cfg(test)]
mod tests {
    use super::ucc_proxy_verify_certs;

    #[test]
    fn ucc_proxy_verifies_when_unset() {
        assert!(ucc_proxy_verify_certs(None));
    }

    #[test]
    fn ucc_proxy_verifies_for_legacy_false_values() {
        for value in ["false", "FALSE", "False", "0"] {
            assert!(ucc_proxy_verify_certs(Some(value)), "{value} must keep verification on");
        }
    }

    #[test]
    fn ucc_proxy_verifies_for_other_values() {
        for value in [
            "",
            "true",
            "1",
            "no",
            "off",
            "INSECURE",
            "Insecure",
            " insecure",
            "insecure ",
        ] {
            assert!(
                ucc_proxy_verify_certs(Some(value)),
                "{value:?} must keep verification on"
            );
        }
    }

    #[test]
    fn ucc_proxy_skips_verification_only_for_insecure() {
        assert!(!ucc_proxy_verify_certs(Some("insecure")));
    }
}

#[cfg(all(test, feature = "s3"))]
mod condition_tests {
    use futures::StreamExt;
    use storage_core_builder::traits::{BoxStream, StorageError};
    use tonic::Code;

    use super::{missing_fails_condition, stream_missing_fails_condition};
    use crate::s3::error::Error;

    fn not_found() -> StorageError {
        Error::not_found("nothing there").into()
    }

    fn precondition_failed() -> StorageError {
        Error::precondition_failed("if_match_etag was set but no resource exists at the address").into()
    }

    fn code(error: &StorageError) -> Code {
        error.tonic_status().code()
    }

    #[test]
    fn a_missing_object_fails_a_conditional_operation() {
        let error = missing_fails_condition(true, not_found(), precondition_failed);
        assert_eq!(code(&error), Code::FailedPrecondition);
    }

    #[test]
    fn a_missing_object_stays_not_found_without_a_condition() {
        let error = missing_fails_condition(false, not_found(), precondition_failed);
        assert_eq!(code(&error), Code::NotFound);
    }

    #[test]
    fn other_errors_pass_through_a_conditional_operation() {
        let error = missing_fails_condition(true, Error::internal("boom").into(), precondition_failed);
        assert_eq!(code(&error), Code::Internal);
    }

    #[tokio::test]
    async fn an_object_gone_mid_stream_fails_the_condition() {
        let stream: BoxStream<u32> = Box::pin(futures::stream::iter([Ok(1), Err(not_found())]));
        let items: Vec<_> = stream_missing_fails_condition(true, stream, precondition_failed)
            .collect()
            .await;
        assert_eq!(*items[0].as_ref().unwrap(), 1);
        assert_eq!(code(items[1].as_ref().unwrap_err()), Code::FailedPrecondition);

        let stream: BoxStream<u32> = Box::pin(futures::stream::iter([Err(not_found())]));
        let items: Vec<_> = stream_missing_fails_condition(false, stream, precondition_failed)
            .collect()
            .await;
        assert_eq!(code(items[0].as_ref().unwrap_err()), Code::NotFound);
    }
}

#[cfg(all(test, feature = "s3"))]
mod pinned_etag_tests {
    use storage_core_builder::traits::StorageError;

    use super::{check_pinned_etag, instance_etag, mismatch_is_missing, pinned_or_conditional_etag};
    use crate::s3::error::Error;

    const PLAIN: &str = "https://bucket.example.com/key";
    const PINNED: &str = "https://bucket.example.com/key?etag=%22e1%22";
    /// The same instance named with an unquoted etag value.
    const PINNED_UNQUOTED: &str = "https://bucket.example.com/key?etag=e1";

    fn gone() -> StorageError {
        Error::not_found("gone").into()
    }

    fn code(error: &StorageError) -> tonic::Code {
        error.tonic_status().code()
    }

    #[test]
    fn pinned_or_conditional_etag_resolves_the_one_etag_to_match() {
        // (address, caller if_match, expected etag, expected pinned)
        let cases: [(&str, Option<&str>, Option<&str>, bool); 7] = [
            (PLAIN, None, None, false),
            (PLAIN, Some("\"x\""), Some("\"x\""), false),
            (PINNED, None, Some("\"e1\""), true),
            (PINNED, Some("\"e1\""), Some("\"e1\""), true),
            (PINNED, Some("e1"), Some("\"e1\""), true),
            (PINNED_UNQUOTED, None, Some("\"e1\""), true),
            (PINNED_UNQUOTED, Some("\"e1\""), Some("\"e1\""), true),
        ];
        for (address, if_match, etag, pinned) in cases {
            assert_eq!(
                pinned_or_conditional_etag(address, if_match),
                Ok((etag.map(str::to_string), pinned)),
                "{address} if_match={if_match:?}"
            );
        }
    }

    #[test]
    fn pinned_or_conditional_etag_rejects_a_conflicting_if_match() {
        for if_match in ["\"e2\"", "e2"] {
            assert!(
                pinned_or_conditional_etag(PINNED, Some(if_match)).is_err(),
                "{if_match}"
            );
        }
    }

    #[test]
    fn check_pinned_etag_compares_strong_etags() {
        assert!(check_pinned_etag(PLAIN, "\"anything\"", gone).is_ok());
        for current in ["\"e1\"", "e1"] {
            assert!(check_pinned_etag(PINNED, current, gone).is_ok(), "{current}");
            assert!(check_pinned_etag(PINNED_UNQUOTED, current, gone).is_ok(), "{current}");
        }
        for current in ["\"e2\"", "", "W/\"e1\""] {
            let error = check_pinned_etag(PINNED, current, gone).expect_err(current);
            assert_eq!(code(&error), tonic::Code::NotFound, "{current}");
        }
    }

    #[test]
    fn mismatch_is_missing_maps_only_a_pinned_failed_precondition() {
        let failed_precondition = || -> StorageError { Error::precondition_failed("p").into() };
        let internal = || -> StorageError { Error::internal("i").into() };
        assert_eq!(
            code(&mismatch_is_missing(true, failed_precondition(), gone)),
            tonic::Code::NotFound
        );
        assert_eq!(
            code(&mismatch_is_missing(false, failed_precondition(), gone)),
            tonic::Code::FailedPrecondition
        );
        assert_eq!(
            code(&mismatch_is_missing(true, internal(), gone)),
            tonic::Code::Internal
        );
    }

    #[test]
    fn instance_etag_falls_back_to_the_identity_of_an_injected_v1beta_stat() {
        let info = |etag: &str, identity: &str| storage_core_util::api_types::ResourceInfo {
            encoded_identity: identity.to_string(),
            resource_address: String::new(),
            versioned_resource_address: None,
            etag: etag.to_string(),
            data_object_size: None,
            last_modified_timestamp: None,
            native_metadata: Default::default(),
        };
        // A backend stat fills etag.
        assert_eq!(instance_etag(&info("\"e1\"", "")), "\"e1\"");
        // A v1beta stat injected by the list cache has only the identity, with or without a version.
        let injected = info("", PINNED);
        assert_eq!(instance_etag(&injected), "\"e1\"");
        assert!(check_pinned_etag(PINNED, &instance_etag(&injected), gone).is_ok());
        let versioned = info("", "https://bucket.example.com/key?etag=%22e1%22&version-id=v1");
        assert_eq!(instance_etag(&versioned), "\"e1\"");
        assert_eq!(instance_etag(&info("", PLAIN)), "");
    }
}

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

use http::{
    header::{AUTHORIZATION, COOKIE, PROXY_AUTHORIZATION},
    HeaderName,
};
use serde::{de::Error as _, Deserialize};
use snafu::{OptionExt as _, Snafu};

/// Headers that carry caller credentials. Access log records are shipped to log storage that is
/// readable by more people than the credentials are meant for.
const CREDENTIAL_HEADER_NAMES: [HeaderName; 3] = [AUTHORIZATION, COOKIE, PROXY_AUTHORIZATION];

/// The name of a request header whose value is copied into access log records. Names are
/// normalized to lowercase, and credential headers are rejected.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CapturedHeaderName(HeaderName);

impl CapturedHeaderName {
    pub fn as_header_name(&self) -> &HeaderName {
        &self.0
    }
}

impl TryFrom<&str> for CapturedHeaderName {
    type Error = InvalidCapturedHeaderName;

    fn try_from(name: &str) -> Result<Self, Self::Error> {
        use invalid_captured_header_name::*;

        let header_name = HeaderName::from_bytes(name.as_bytes())
            .ok()
            .context(Malformed { name })?;
        if CREDENTIAL_HEADER_NAMES.contains(&header_name) {
            return Credential { name }.fail();
        }

        Ok(Self(header_name))
    }
}

impl<'de> Deserialize<'de> for CapturedHeaderName {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        let name = String::deserialize(deserializer)?;

        Self::try_from(name.as_str()).map_err(D::Error::custom)
    }
}

/// A header name that cannot be captured in access log records.
#[derive(Debug, Snafu)]
#[snafu(visibility(pub), module, context(suffix(false)))]
pub enum InvalidCapturedHeaderName {
    #[snafu(display("access log header {name:?} is not a valid header name"))]
    Malformed {
        name: String,
        #[snafu(provide, implicit)]
        location: snafu::Location,
    },

    #[snafu(display("access log header {name:?} cannot be captured: credential header"))]
    Credential {
        name: String,
        #[snafu(provide, implicit)]
        location: snafu::Location,
    },
}

#[cfg(test)]
mod tests {
    use rstest::rstest;

    use super::CapturedHeaderName;

    #[test]
    fn test_normalizes_the_name() {
        let name: CapturedHeaderName = serde_json::from_str(r#""X-Request-Id""#).unwrap();
        assert_eq!(name.as_header_name().as_str(), "x-request-id");
    }

    #[rstest]
    #[case("authorization")]
    #[case("Authorization")]
    #[case("proxy-authorization")]
    #[case("cookie")]
    fn test_credential_header_is_rejected(#[case] name: &str) {
        let error = serde_json::from_str::<CapturedHeaderName>(&format!("{name:?}")).unwrap_err();
        assert!(error.to_string().contains("credential header"), "{error}");
    }

    #[rstest]
    #[case("not a header")]
    #[case("")]
    fn test_malformed_name_is_rejected(#[case] name: &str) {
        let error = serde_json::from_str::<CapturedHeaderName>(&format!("{name:?}")).unwrap_err();
        assert!(error.to_string().contains("not a valid header name"), "{error}");
    }
}

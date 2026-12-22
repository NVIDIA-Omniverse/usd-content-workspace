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

use snafu::{Location, Snafu};

/// The maximum length of a resource etag in bytes, quotes included.
const MAX_STRONG_ETAG_LENGTH: usize = 1024;

/// A strong entity tag (RFC 9110 section 8.8.3) in its quoted form. Its characters are restricted to visible ASCII,
/// as the obsolete characters that RFC 9110 still allows should not be generated.
#[derive(Debug, Clone, PartialEq)]
pub struct StrongEtag(String);

impl StrongEtag {
    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl TryFrom<String> for StrongEtag {
    type Error = StrongEtagError;

    fn try_from(etag: String) -> Result<Self, Self::Error> {
        if !is_strong_etag(etag.as_bytes()) {
            return strong_etag_error::Invalid.fail();
        }

        Ok(Self(etag))
    }
}

#[derive(Snafu, Debug)]
#[snafu(visibility(pub), module, context(suffix(false)))]
pub enum StrongEtagError {
    #[snafu(display("resource etag is not a valid strong entity tag"))]
    Invalid {
        #[snafu(provide, implicit)]
        location: Location,
    },
}

fn is_strong_etag(etag: &[u8]) -> bool {
    match etag {
        [b'"', tag @ .., b'"'] => {
            etag.len() <= MAX_STRONG_ETAG_LENGTH && tag.iter().all(|byte| matches!(byte, 0x21 | 0x23..=0x7e))
        },
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use rstest::rstest;

    use super::StrongEtag;

    #[rstest]
    #[case::opaque_tag("\"e1\"")]
    #[case::empty_opaque_tag("\"\"")]
    #[case::visible_characters("\"!#$%&'()*+,-./09:;<=>?@AZ[\\]^_`az{|}~\"")]
    #[case::maximum_length(&format!("\"{}\"", "e".repeat(1022)))]
    fn test_strong_etag_is_kept_as_received(#[case] etag: &str) {
        assert_eq!(StrongEtag::try_from(etag.to_owned()).unwrap().as_str(), etag);
    }

    #[rstest]
    #[case::empty("")]
    #[case::bare("e1")]
    #[case::weak("W/\"e1\"")]
    #[case::single_quote("\"")]
    #[case::unterminated_quote("\"e1")]
    #[case::unopened_quote("e1\"")]
    #[case::inner_quote("\"e\"1\"")]
    #[case::space("\"e 1\"")]
    #[case::control_character("\"e\t1\"")]
    #[case::delete_character("\"e\u{7f}1\"")]
    #[case::non_ascii("\"\u{e9}\"")]
    #[case::too_long(&format!("\"{}\"", "e".repeat(1023)))]
    fn test_invalid_strong_etag_is_rejected(#[case] etag: &str) {
        assert_eq!(
            StrongEtag::try_from(etag.to_owned()).unwrap_err().to_string(),
            "resource etag is not a valid strong entity tag"
        );
    }
}

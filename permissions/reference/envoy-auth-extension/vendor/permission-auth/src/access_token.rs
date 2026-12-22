// SPDX-FileCopyrightText: Copyright 2026 NVIDIA CORPORATION & AFFILIATES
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

use std::fmt;

pub fn extract_access_token<'a>(
    authorization: Option<&'a [u8]>,
    cookie_headers: impl IntoIterator<Item = &'a [u8]>,
    cookie_names: &[String],
) -> Result<&'a str, AccessTokenError> {
    match authorization {
        Some(header) => parse_bearer(header),
        None => find_cookie(cookie_headers, cookie_names).ok_or(AccessTokenError::Missing),
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum AccessTokenError {
    InvalidAuthorizationHeader,
    NotBearer,
    Missing,
}

impl fmt::Display for AccessTokenError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            AccessTokenError::InvalidAuthorizationHeader => {
                write!(f, "Invalid Authorization header format")
            }
            AccessTokenError::NotBearer => {
                write!(f, "Authorization header is not in Bearer format")
            }
            AccessTokenError::Missing => write!(f, "No access token"),
        }
    }
}

impl std::error::Error for AccessTokenError {}

fn parse_bearer(header: &[u8]) -> Result<&str, AccessTokenError> {
    let header = to_visible_ascii(header).ok_or(AccessTokenError::InvalidAuthorizationHeader)?;
    match header.split_once(' ') {
        Some(("Bearer", token)) => Ok(token),
        _ => Err(AccessTokenError::NotBearer),
    }
}

fn to_visible_ascii(bytes: &[u8]) -> Option<&str> {
    bytes
        .iter()
        .all(|&b| (32..127).contains(&b) || b == b'\t')
        .then(|| std::str::from_utf8(bytes).ok())
        .flatten()
}

fn find_cookie<'a>(
    cookie_headers: impl IntoIterator<Item = &'a [u8]>,
    cookie_names: &[String],
) -> Option<&'a str> {
    let mut best: Option<(usize, &'a str)> = None;
    for (name, value) in cookie_headers
        .into_iter()
        .filter_map(to_visible_ascii)
        .flat_map(cookie_pairs)
    {
        let Some(rank) = cookie_names.iter().position(|n| n == name) else {
            continue;
        };
        if value.is_empty() || best.is_some_and(|(best_rank, _)| best_rank <= rank) {
            continue;
        }
        best = Some((rank, value));
        if rank == 0 {
            break;
        }
    }
    best.map(|(_, value)| value)
}

fn cookie_pairs(header: &str) -> impl Iterator<Item = (&str, &str)> {
    header.split(';').filter_map(|pair| {
        let (name, value) = pair.split_once('=')?;
        Some((trim_ows(name), unquote(trim_ows(value))))
    })
}

fn trim_ows(value: &str) -> &str {
    value.trim_matches([' ', '\t'])
}

fn unquote(value: &str) -> &str {
    value
        .strip_prefix('"')
        .and_then(|inner| inner.strip_suffix('"'))
        .unwrap_or(value)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bearer_header_is_used() {
        let token = extract(Some("Bearer header-token"), &[], &[]);

        assert_eq!(token, Ok("header-token"));
    }

    fn extract<'a>(
        authorization: Option<&'a str>,
        cookie_headers: &[&'a str],
        cookie_names: &[&str],
    ) -> Result<&'a str, AccessTokenError> {
        let cookie_names: Vec<String> = cookie_names.iter().map(|n| n.to_string()).collect();
        extract_access_token(
            authorization.map(str::as_bytes),
            cookie_headers.iter().map(|h| h.as_bytes()),
            &cookie_names,
        )
    }

    #[test]
    fn bearer_header_is_preferred_over_cookie() {
        let token = extract(
            Some("Bearer header-token"),
            &["session=cookie-token"],
            &["session"],
        );

        assert_eq!(token, Ok("header-token"));
    }

    #[test]
    fn cookie_is_used_when_authorization_header_is_absent() {
        let token = extract(
            None,
            &["theme=dark; session=cookie-token; lang=en"],
            &["session"],
        );

        assert_eq!(token, Ok("cookie-token"));
    }

    #[test]
    fn configured_cookie_name_order_is_respected() {
        let token = extract(
            None,
            &["fallback=second; primary=first"],
            &["primary", "fallback"],
        );

        assert_eq!(token, Ok("first"));
    }

    #[test]
    fn later_configured_cookie_is_used_when_earlier_is_absent() {
        let token = extract(None, &["fallback=second"], &["primary", "fallback"]);

        assert_eq!(token, Ok("second"));
    }

    #[test]
    fn every_cookie_header_field_is_read() {
        let token = extract(
            None,
            &["theme=dark", "fallback=second", "primary=first"],
            &["primary", "fallback"],
        );

        assert_eq!(token, Ok("first"));
    }

    #[test]
    fn first_occurrence_of_duplicate_cookie_is_used() {
        let token = extract(
            None,
            &["session=first; session=second", "session=third"],
            &["session"],
        );

        assert_eq!(token, Ok("first"));
    }

    #[test]
    fn quoted_cookie_value_is_unquoted() {
        let token = extract(None, &["session=\"cookie-token\""], &["session"]);

        assert_eq!(token, Ok("cookie-token"));
    }

    #[test]
    fn surrounding_whitespace_is_ignored() {
        let token = extract(
            None,
            &["  theme=dark ;\tsession = cookie-token  "],
            &["session"],
        );

        assert_eq!(token, Ok("cookie-token"));
    }

    #[test]
    fn empty_cookie_values_are_skipped() {
        let token = extract(
            None,
            &["primary=; session=\"\"; fallback=second"],
            &["primary", "session", "fallback"],
        );

        assert_eq!(token, Ok("second"));
    }

    #[test]
    fn unrelated_and_differently_cased_cookies_are_ignored() {
        let token = extract(None, &["Session=a; session_id=b; xsession=c"], &["session"]);

        assert_eq!(token, Err(AccessTokenError::Missing));
    }

    #[test]
    fn cookie_without_value_separator_is_ignored() {
        let token = extract(None, &["session; other=value"], &["session"]);

        assert_eq!(token, Err(AccessTokenError::Missing));
    }

    #[test]
    fn unreadable_cookie_header_is_skipped() {
        let cookie_names = vec!["session".to_string()];
        let unreadable: &[u8] = b"session=\xff";
        let readable: &[u8] = b"session=cookie-token";

        let token = extract_access_token(None, [unreadable, readable], &cookie_names);

        assert_eq!(token, Ok("cookie-token"));
    }

    #[test]
    fn non_bearer_authorization_header_is_rejected_even_with_valid_cookie() {
        let token = extract(
            Some("Basic dXNlcjpwYXNz"),
            &["session=cookie-token"],
            &["session"],
        );

        assert_eq!(token, Err(AccessTokenError::NotBearer));
    }

    #[test]
    fn unreadable_authorization_header_is_rejected_even_with_valid_cookie() {
        let cookie_names = vec!["session".to_string()];
        let authorization: &[u8] = b"Bearer t\xf6ken";
        let cookie: &[u8] = b"session=cookie-token";

        let token = extract_access_token(Some(authorization), [cookie], &cookie_names);

        assert_eq!(token, Err(AccessTokenError::InvalidAuthorizationHeader));
    }

    #[test]
    fn cookies_are_ignored_without_configured_names() {
        let token = extract(None, &["session=cookie-token"], &[]);

        assert_eq!(token, Err(AccessTokenError::Missing));
    }

    #[test]
    fn missing_header_and_cookies_is_reported() {
        let token = extract(None, &[], &["session"]);

        assert_eq!(token, Err(AccessTokenError::Missing));
    }
}

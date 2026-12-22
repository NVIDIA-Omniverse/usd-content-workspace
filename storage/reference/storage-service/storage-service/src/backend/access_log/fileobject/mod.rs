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

use crate::access_log::context::AccessContext;
use futures::StreamExt;
use serde_json::Value;
use storage_core::traits::BoxStream;

pub mod v1alpha;
pub mod v1beta;
pub mod v1beta2;

fn capture_read_response<T: Send + 'static>(
    context: AccessContext,
    stream: BoxStream<T>,
    get_metadata: impl Fn(&T) -> Option<Value> + Send + 'static,
    get_response: impl Fn(Value, &T) -> Option<Value> + Send + 'static,
) -> BoxStream<T> {
    enum ReadState {
        AwaitingMetadata,
        AwaitingBody(Value),
        Finished,
    }

    let mut state = ReadState::AwaitingMetadata;

    stream
        .inspect(move |result| {
            state = match (result, std::mem::replace(&mut state, ReadState::Finished)) {
                (Ok(message), ReadState::AwaitingMetadata) => {
                    if let Some(metadata) = get_metadata(message) {
                        ReadState::AwaitingBody(metadata)
                    } else {
                        ReadState::Finished
                    }
                },
                (Ok(message), ReadState::AwaitingBody(metadata)) => {
                    if let Some(detail) = get_response(metadata, message) {
                        context.stage_unary(detail);
                    }

                    ReadState::Finished
                },
                (Err(_), _) | (Ok(_), ReadState::Finished) => ReadState::Finished,
            };
        })
        .boxed()
}

fn sanitize_redirect_url(url: &str) -> String {
    match url.find(['?', '#']) {
        Some(index) => format!("{}<redacted>", &url[..=index]),
        None => url.to_owned(),
    }
}

#[cfg(test)]
mod tests {
    use super::sanitize_redirect_url;

    #[rstest::rstest]
    #[case::without_query_or_fragment("https://example.com/object", "https://example.com/object")]
    #[case::query_only(
        "https://example.com/object?signature=secret",
        "https://example.com/object?<redacted>"
    )]
    #[case::fragment_only("https://example.com/object#secret", "https://example.com/object#<redacted>")]
    #[case::query_and_fragment(
        "https://example.com/object?signature=secret#fragment",
        "https://example.com/object?<redacted>"
    )]
    fn test_sanitize_redirect_url(#[case] url: &str, #[case] expected: &str) {
        assert_eq!(sanitize_redirect_url(url), expected);
    }
}

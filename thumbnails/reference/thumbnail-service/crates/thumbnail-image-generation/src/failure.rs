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

//! Shared generation failure classes; delivery policy stays with the worker.

use std::fmt;

/// Which stage of the pipeline failed, used as a metric label and in the log
/// line that precedes every permanent acknowledgement.
///
/// One variant per stage that can fail, deliberately. A class that absorbs
/// several stages tells an operator only that something went wrong somewhere in
/// the middle, which is the visibility the metric exists to provide in the first
/// place now that there is no task table to query.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FailureClass {
    /// The message did not satisfy the generate contract.
    Validation,
    /// The message asked for a processor this build does not implement.
    UnsupportedProcessor,
    /// No outbound credential could be obtained. Nothing to do with the message
    /// or its source: every conversion fails this way while it lasts.
    Credential,
    /// The source object does not exist.
    SourceMissing,
    /// The source exists but could not be transferred out of storage.
    Download,
    /// No decoder handles the source format.
    UnsupportedFormat,
    /// The source bytes could not be decoded, or exceeded a decode bound.
    Decode,
    /// The thumbnail could not be written in the requested output format.
    Encode,
    /// The thumbnail could not be written to its destination.
    Upload,
    /// thumbnail-service did not record the association.
    Associate,
}

impl FailureClass {
    /// Whether a failure of this class happened after decoding began.
    ///
    /// Used to decide whether a delivery's elapsed time belongs in the conversion
    /// latency distribution. The classes before this line reject the message or
    /// its source without decoding anything, and they are fast — so counting them
    /// as conversion latency pulls the distribution down systematically rather
    /// than adding noise.
    pub fn is_after_conversion_started(self) -> bool {
        match self {
            Self::Validation
            | Self::UnsupportedProcessor
            | Self::Credential
            | Self::SourceMissing
            | Self::Download
            | Self::UnsupportedFormat => false,
            Self::Decode | Self::Encode | Self::Upload | Self::Associate => true,
        }
    }
}

impl FailureClass {
    /// The stable string used as a metric label. Kept explicit rather than
    /// derived from the variant name so a rename cannot silently break a
    /// dashboard.
    pub fn as_label(self) -> &'static str {
        match self {
            Self::Validation => "validation",
            Self::UnsupportedProcessor => "unsupported_processor",
            Self::Credential => "credential",
            Self::SourceMissing => "source_missing",
            Self::Download => "download",
            Self::UnsupportedFormat => "unsupported_format",
            Self::Decode => "decode",
            Self::Encode => "encode",
            Self::Upload => "upload",
            Self::Associate => "associate",
        }
    }

    /// Every class, in pipeline order.
    ///
    /// This is the one list; counters are stored by position in it and metric
    /// rendering walks it, so a class cannot exist without being reported. The
    /// guard against forgetting to add one is
    /// `outcome::tests::every_variant_is_listed_in_all` in the task-worker crate,
    /// whose match is exhaustive: a new variant fails to compile there until
    /// it is named, and naming it without adding it here fails the assertion.
    pub const ALL: [FailureClass; 10] = [
        Self::Validation,
        Self::UnsupportedProcessor,
        Self::Credential,
        Self::SourceMissing,
        Self::Download,
        Self::UnsupportedFormat,
        Self::Decode,
        Self::Encode,
        Self::Upload,
        Self::Associate,
    ];

    /// Position in [`FailureClass::ALL`], used to index the counter array.
    ///
    /// Derived from the list rather than written out a second time, so the two
    /// cannot disagree about which slot a class owns.
    pub fn index(self) -> usize {
        Self::ALL
            .iter()
            .position(|class| *class == self)
            .expect("every failure class is listed in FailureClass::ALL")
    }
}

impl fmt::Display for FailureClass {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_label())
    }
}

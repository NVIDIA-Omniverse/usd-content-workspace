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

//! Processing limits shared by worker and inline generation startup.

use clap::Args;

#[derive(Args, Clone, Debug)]
pub struct ProcessingLimitsArgs {
    /// Conversions in flight at once, per replica.
    ///
    /// Two rather than four because the pod's memory limit is
    /// `max_concurrent_conversions × max_transform_peak_bytes + idle`, and
    /// buying the fourth concurrent conversion costs 2 GiB of ceiling for
    /// throughput the HPA can supply by adding a replica instead.
    #[arg(
        long = "max-concurrent-conversions",
        env = "MAX_CONCURRENT_CONVERSIONS",
        default_value_t = 2,
        value_parser = parse_positive_usize,
    )]
    pub max_concurrent_conversions: usize,

    /// Largest source the worker will download and decode.
    #[arg(
        long = "max-source-bytes",
        env = "MAX_SOURCE_BYTES",
        default_value_t = Self::DEFAULT_MAX_SOURCE_BYTES,
        value_parser = clap::value_parser!(u64).range(1..),
    )]
    pub max_source_bytes: u64,

    /// Largest decoded image the worker will allocate for. Sized together with
    /// `max_concurrent_conversions` and the pod's memory limit: the worst case is
    /// the product of the two, times eight bytes per pixel. That eight needs
    /// both a PNG source (16-bit gray+alpha decodes to 4 B/px and passes
    /// `max_alloc` at the full pixel bound) and an output encoding that cannot
    /// carry alpha (JPEG). Chart-default PNG output skips flatten and stays at
    /// 4 B/px. Either half alone is not the 8 B/px path.
    #[arg(
        long = "max-decoded-pixels",
        env = "MAX_DECODED_PIXELS",
        default_value_t = Self::DEFAULT_MAX_DECODED_PIXELS,
        value_parser = clap::value_parser!(u64).range(1..),
    )]
    pub max_decoded_pixels: u64,

    /// Largest peak allocation a single resample may reach.
    ///
    /// Separate from `max_decoded_pixels` because the resample allocates more
    /// than the image it produces: its working buffer takes the *source's*
    /// width and the *target's* height at 16 B/px, so a source well inside the
    /// decode bound can still peak in gigabytes for a small thumbnail. This is
    /// the figure the pod's memory limit is sized against, times
    /// `max_concurrent_conversions`.
    #[arg(
        long = "max-transform-peak-bytes",
        env = "MAX_TRANSFORM_PEAK_BYTES",
        default_value_t = Self::DEFAULT_MAX_TRANSFORM_PEAK_BYTES,
        value_parser = clap::value_parser!(u64).range(1..),
    )]
    pub max_transform_peak_bytes: u64,
}
impl ProcessingLimitsArgs {
    pub const DEFAULT_MAX_SOURCE_BYTES: u64 = 64 * 1024 * 1024;
    pub const DEFAULT_MAX_DECODED_PIXELS: u64 = 64 * 1_000_000;
    pub const DEFAULT_MAX_TRANSFORM_PEAK_BYTES: u64 = 1024 * 1024 * 1024;
}

impl Default for ProcessingLimitsArgs {
    fn default() -> Self {
        Self {
            max_concurrent_conversions: 2,
            max_source_bytes: Self::DEFAULT_MAX_SOURCE_BYTES,
            max_decoded_pixels: Self::DEFAULT_MAX_DECODED_PIXELS,
            max_transform_peak_bytes: Self::DEFAULT_MAX_TRANSFORM_PEAK_BYTES,
        }
    }
}

/// `clap::value_parser!(usize)` has no `range`, so the floor is spelled out.
fn parse_positive_usize(value: &str) -> Result<usize, String> {
    let parsed: usize = value
        .trim()
        .parse()
        .map_err(|_| format!("expected a positive integer, got '{value}'"))?;
    if parsed == 0 {
        return Err("must be at least 1".to_string());
    }
    Ok(parsed)
}

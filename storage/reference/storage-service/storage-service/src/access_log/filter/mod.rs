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

use enum_map::EnumMap;

use super::transport::operations::Operation;

mod config;

pub use config::OperationFilterConfig;

#[derive(Debug)]
pub struct OperationFilter(EnumMap<Operation, bool>);

impl OperationFilter {
    pub fn new(config: &OperationFilterConfig) -> Self {
        let (listed, unlisted_logged) = match config {
            OperationFilterConfig::All => (&[][..], true),
            OperationFilterConfig::Include(operations) => (operations.as_slice(), false),
            OperationFilterConfig::Exclude(operations) => (operations.as_slice(), true),
        };
        let mut logged = EnumMap::from_fn(|_| unlisted_logged);
        for &operation in listed {
            logged[operation] = !unlisted_logged;
        }

        Self(logged)
    }

    /// Calls without an operation matched no business endpoint and are always logged.
    pub fn logs(&self, operation: Option<Operation>) -> bool {
        operation.is_none_or(|operation| self.0[operation])
    }
}

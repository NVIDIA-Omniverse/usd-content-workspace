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

use serde::Deserialize;
use snafu::Snafu;

use crate::access_log::transport::operations::Operation;

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(try_from = "OperationLists")]
pub enum OperationFilterConfig {
    #[default]
    All,
    Include(Vec<Operation>),
    Exclude(Vec<Operation>),
}

impl TryFrom<OperationLists> for OperationFilterConfig {
    type Error = OperationFilterConfigError;

    fn try_from(lists: OperationLists) -> Result<Self, Self::Error> {
        match (lists.include.is_empty(), lists.exclude.is_empty()) {
            (true, true) => Ok(Self::All),
            (false, true) => Ok(Self::Include(lists.include)),
            (true, false) => Ok(Self::Exclude(lists.exclude)),
            (false, false) => operation_filter_config_error::BothListsSet.fail(),
        }
    }
}

#[derive(Debug, Snafu)]
#[snafu(visibility(pub), module, context(suffix(false)))]
pub enum OperationFilterConfigError {
    #[snafu(display("include and exclude must not both be set"))]
    BothListsSet {
        #[snafu(provide, implicit)]
        location: snafu::Location,
    },
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct OperationLists {
    include: Vec<Operation>,
    exclude: Vec<Operation>,
}

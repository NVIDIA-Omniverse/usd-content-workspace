// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

mod cache;
pub use cache::*;

mod error;
pub(crate) use error::Error;

// v1alpha keeps serving the resource identity surface, deprecated in favour of v1beta2.
#[allow(deprecated)]
mod v1alpha;
// v1beta keeps serving the resource identity surface, deprecated in favour of v1beta2.
#[allow(deprecated)]
mod v1beta;
mod v1beta2;

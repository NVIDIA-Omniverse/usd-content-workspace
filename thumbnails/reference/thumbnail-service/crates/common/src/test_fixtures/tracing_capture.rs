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

//! Scoped tracing captures that remain reliable when other tests emit events.

use std::sync::OnceLock;
use tracing::{subscriber::NoSubscriber, Dispatch, Subscriber};

static INTEREST_SENTINEL: OnceLock<Dispatch> = OnceLock::new();

/// Register a subscriber for use with `WithSubscriber` or `with_default`.
///
/// With only one registered dispatcher, tracing-core 0.1.36 initializes a new
/// callsite's cached interest from the registering thread's default. A parallel
/// test without a subscriber can therefore cache `never` even while a capture
/// on another thread needs that event. Binding the capture to every future poll
/// does not fix that process-wide cache.
///
/// Keep a second, registered dispatcher alive for the process lifetime so new
/// callsites consult every live subscriber. The no-op sentinel neither installs
/// a global default nor receives captured events. `Dispatch::none()` cannot be
/// used here because it does not register a dispatcher. Creating the capture
/// after the sentinel also rebuilds interest for previously registered sites.
pub fn dispatch<S>(subscriber: S) -> Dispatch
where
    S: Subscriber + Send + Sync + 'static,
{
    INTEREST_SENTINEL.get_or_init(|| Dispatch::new(NoSubscriber::default()));
    Dispatch::new(subscriber)
}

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

//! Keep this regression alone in its test binary. Other tests registering live
//! dispatchers could hide the single-dispatcher cache bug this must detect.

use std::sync::{Arc, Mutex};
use thumbnail_common::test_fixtures::tracing_capture;

#[derive(Clone, Default)]
struct Writer(Arc<Mutex<Vec<u8>>>);

impl std::io::Write for Writer {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(bytes);
        Ok(bytes.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for Writer {
    type Writer = Self;

    fn make_writer(&'a self) -> Self {
        self.clone()
    }
}

fn capture() -> (tracing::Dispatch, Writer) {
    let writer = Writer::default();
    let subscriber = tracing_subscriber::fmt()
        .without_time()
        .with_ansi(false)
        .with_max_level(tracing::Level::WARN)
        .with_writer(writer.clone())
        .finish();
    (tracing_capture::dispatch(subscriber), writer)
}

fn first_callsite() {
    tracing::warn!("first capture probe");
}

fn second_callsite() {
    tracing::warn!("second capture probe");
}

fn emit_without_subscriber(probe: fn()) {
    std::thread::spawn(move || {
        // Unlike Dispatch::new(NoSubscriber), none() installs a local default
        // without registering a second dispatcher that would mask the bug.
        tracing::dispatcher::with_default(&tracing::Dispatch::none(), probe);
    })
    .join()
    .unwrap();
}

fn lines(writer: &Writer) -> Vec<String> {
    String::from_utf8(writer.0.lock().unwrap().clone())
        .unwrap()
        .lines()
        .map(str::to_owned)
        .collect()
}

#[test]
fn unsubscribed_first_registration_cannot_disable_scoped_captures() {
    let (first_dispatch, first_writer) = capture();
    emit_without_subscriber(first_callsite);
    assert!(lines(&first_writer).is_empty());
    tracing::dispatcher::with_default(&first_dispatch, first_callsite);
    let first_lines = lines(&first_writer);
    assert_eq!(first_lines.len(), 1);
    assert!(first_lines[0].contains("first capture probe"));

    // Recreate the only capture, then register another fresh callsite from an
    // unsubscribed thread. The sentinel must outlive the first capture.
    drop(first_dispatch);
    let (second_dispatch, second_writer) = capture();
    emit_without_subscriber(second_callsite);
    assert!(lines(&second_writer).is_empty());
    tracing::dispatcher::with_default(&second_dispatch, second_callsite);
    let second_lines = lines(&second_writer);
    assert_eq!(second_lines.len(), 1);
    assert!(second_lines[0].contains("second capture probe"));
    assert_eq!(lines(&first_writer), first_lines);
}

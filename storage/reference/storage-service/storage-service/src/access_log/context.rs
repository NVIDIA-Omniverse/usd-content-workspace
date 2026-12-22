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

use std::{
    collections::{HashMap, VecDeque},
    sync::Arc,
};

use parking_lot::Mutex;
use serde_json::Value;

use super::{
    transport::operations::Operation,
    types::{AccessLogEmitter, AccessLogEntry, LogicalRequest, LogicalResponse, Transport},
};

#[derive(Clone)]
pub struct AccessContext(Arc<AccessContextInner>);

impl AccessContext {
    pub fn new(
        transport: Transport,
        endpoint: String,
        operation: Option<Operation>,
        headers: HashMap<String, String>,
        emitter: AccessLogEmitter,
    ) -> Self {
        Self(Arc::new(AccessContextInner {
            transport,
            endpoint,
            operation,
            headers,
            emitter,
            state: Mutex::new(State::default()),
        }))
    }

    pub fn register_unary(extensions: &http::Extensions, params: Value) -> Self {
        Self::try_register_unary(extensions, || params).unwrap()
    }

    pub fn try_register_unary(extensions: &http::Extensions, params: impl FnOnce() -> Value) -> Option<Self> {
        let context = extensions.get::<Self>()?.clone();
        context.register(State::Unary(UnaryState {
            request: LogicalRequest {
                params: params(),
                index: None,
            },
            pending: VecDeque::new(),
        }));

        Some(context)
    }

    pub fn register_streaming(extensions: &http::Extensions, params: Value) -> Self {
        let context = extensions.get::<Self>().unwrap().clone();
        context.register(State::Streaming(StreamingState {
            request: Arc::new(LogicalRequest { params, index: None }),
            pending: VecDeque::new(),
            next_response: 0,
        }));

        context
    }

    pub fn register_collapsed_stream(extensions: &http::Extensions, params: Value) -> Self {
        let context = extensions.get::<Self>().unwrap().clone();
        context.register(State::CollapsedStream(CollapsedStreamState {
            request: LogicalRequest { params, index: None },
            detail: None,
        }));

        context
    }

    pub fn register_batch(extensions: &http::Extensions, params: impl IntoIterator<Item = Value>) -> Self {
        let context = extensions.get::<Self>().unwrap().clone();
        let requests: VecDeque<_> = params
            .into_iter()
            .enumerate()
            .map(|(index, params)| LogicalRequest {
                params,
                index: Some(index),
            })
            .collect();
        let registered = if requests.is_empty() {
            State::TransportOnly
        } else {
            State::Batch(BatchState {
                requests,
                pending: VecDeque::new(),
                completed: HashMap::new(),
                next_request: 0,
            })
        };
        context.register(registered);

        context
    }

    pub fn stage_unary(&self, detail: Value) {
        self.stage_batch([(0, detail)]);
    }

    pub fn stage_batch(&self, responses: impl IntoIterator<Item = (usize, Value)>) {
        let responses = responses.into_iter().collect();

        self.0.state.lock().stage(Group { responses });
    }

    pub fn forwarded(&self, messages: usize) {
        let emissions = self.0.state.lock().forwarded(messages);
        self.emit(emissions);
    }

    pub fn finish(&self, status: u32) {
        let state = std::mem::replace(&mut *self.0.state.lock(), State::Finished);
        let unanswered_status = match self.0.transport {
            Transport::Rest => status,
            Transport::Grpc => 1,
        };
        self.emit(state.finish(status, unanswered_status));
    }

    fn register(&self, registered: State) {
        let mut state = self.0.state.lock();
        if matches!(*state, State::AwaitingCapture) {
            *state = registered;
        }
    }

    fn emit(&self, emissions: Vec<Emission>) {
        for emission in emissions {
            let (index, is_final) = match emission.kind {
                ResponseKind::Unary => (None, None),
                ResponseKind::StreamMessage(index) => (Some(index), None),
                ResponseKind::StreamFinal(index) => (Some(index), Some(true)),
            };
            let entry = AccessLogEntry {
                transport: self.0.transport,
                endpoint: &self.0.endpoint,
                operation: self.0.operation,
                headers: &self.0.headers,
                request: emission.request.as_ref().map(AsRef::as_ref),
                response: LogicalResponse {
                    status: emission.status,
                    detail: emission.detail.as_ref(),
                    index,
                    is_final,
                },
            };
            (self.0.emitter)(&entry);
        }
    }
}

struct AccessContextInner {
    transport: Transport,
    endpoint: String,
    operation: Option<Operation>,
    headers: HashMap<String, String>,
    emitter: AccessLogEmitter,
    state: Mutex<State>,
}

#[derive(Default)]
enum State {
    #[default]
    AwaitingCapture,
    TransportOnly,
    Unary(UnaryState),
    UnaryForwarded,
    CollapsedStream(CollapsedStreamState),
    Streaming(StreamingState),
    Batch(BatchState),
    Finished,
}

impl State {
    fn stage(&mut self, group: Group) {
        match self {
            Self::Unary(unary) => unary.pending.push_back(group),
            Self::CollapsedStream(stream) => {
                if let Some((_, detail)) = group.responses.into_iter().last() {
                    stream.detail = Some(detail);
                }
            },
            Self::Streaming(stream) => {
                stream.pending.push_back(StreamGroup {
                    group,
                    index: stream.next_response,
                });
                stream.next_response += 1;
            },
            Self::Batch(batch) => batch.pending.push_back(group),
            Self::AwaitingCapture | Self::TransportOnly | Self::UnaryForwarded | Self::Finished => {},
        }
    }

    fn forwarded(&mut self, messages: usize) -> Vec<Emission> {
        let mut emissions = Vec::new();
        match self {
            Self::Unary(unary) => {
                for _ in 0..messages {
                    let Some(group) = unary.pending.pop_front() else { break };
                    if let Some((_, detail)) = group.responses.into_iter().next() {
                        let Self::Unary(unary) = std::mem::replace(self, Self::UnaryForwarded) else {
                            unreachable!()
                        };
                        emissions.push(Emission::unary(Some(unary.request), 0, Some(detail)));

                        break;
                    }
                }
            },
            Self::Streaming(stream) => {
                for _ in 0..messages {
                    let Some(group) = stream.pending.pop_front() else { break };
                    stream.commit(group, 0, &mut emissions);
                }
            },
            Self::Batch(batch) => {
                for _ in 0..messages {
                    let Some(group) = batch.pending.pop_front() else { break };
                    batch.commit(group, 0, &mut emissions);
                }
            },
            Self::AwaitingCapture
            | Self::TransportOnly
            | Self::UnaryForwarded
            | Self::CollapsedStream(_)
            | Self::Finished => {},
        }

        emissions
    }

    fn finish(self, status: u32, unanswered_status: u32) -> Vec<Emission> {
        let mut emissions = Vec::new();
        match self {
            Self::AwaitingCapture | Self::TransportOnly => emissions.push(Emission::unary(None, status, None)),
            Self::Unary(unary) => {
                let detail = unary
                    .pending
                    .into_iter()
                    .flat_map(|group| group.responses)
                    .next()
                    .map(|(_, detail)| detail);
                emissions.push(Emission::unary(Some(unary.request), status, detail));
            },
            Self::CollapsedStream(stream) => {
                emissions.push(Emission::unary(Some(stream.request), status, stream.detail));
            },
            Self::Streaming(mut stream) => {
                while let Some(group) = stream.pending.pop_front() {
                    stream.commit(group, status, &mut emissions);
                }

                emissions.push(Emission {
                    request: Some(RequestData::Shared(stream.request)),
                    status,
                    detail: None,
                    kind: ResponseKind::StreamFinal(stream.next_response),
                });
            },
            Self::Batch(mut batch) => {
                while let Some(group) = batch.pending.pop_front() {
                    batch.commit(group, status, &mut emissions);
                }

                while let Some(request) = batch.requests.pop_front() {
                    let (detail, status) = batch
                        .completed
                        .remove(&batch.next_request)
                        .map_or((None, unanswered_status), |(detail, status)| (Some(detail), status));
                    emissions.push(Emission::unary(Some(request), status, detail));
                    batch.next_request += 1;
                }
            },
            Self::UnaryForwarded | Self::Finished => {},
        }

        emissions
    }
}

struct UnaryState {
    request: LogicalRequest,
    pending: VecDeque<Group>,
}

struct CollapsedStreamState {
    request: LogicalRequest,
    detail: Option<Value>,
}

struct StreamingState {
    request: Arc<LogicalRequest>,
    pending: VecDeque<StreamGroup>,
    next_response: usize,
}

impl StreamingState {
    fn commit(&self, group: StreamGroup, status: u32, emissions: &mut Vec<Emission>) {
        for (_, detail) in group.group.responses {
            emissions.push(Emission {
                request: Some(RequestData::Shared(Arc::clone(&self.request))),
                status,
                detail: Some(detail),
                kind: ResponseKind::StreamMessage(group.index),
            });
        }
    }
}

struct BatchState {
    requests: VecDeque<LogicalRequest>,
    pending: VecDeque<Group>,
    // Completed entries wait behind unanswered entries, requiring O(batch size) metadata.
    completed: HashMap<usize, (Value, u32)>,
    next_request: usize,
}

impl BatchState {
    fn commit(&mut self, group: Group, status: u32, emissions: &mut Vec<Emission>) {
        for (index, detail) in group.responses {
            if index >= self.next_request && index - self.next_request < self.requests.len() {
                self.completed.entry(index).or_insert((detail, status));
            }

            while let Some((detail, status)) = self.completed.remove(&self.next_request) {
                emissions.push(Emission::unary(self.requests.pop_front(), status, Some(detail)));
                self.next_request += 1;
            }
        }
    }
}

struct Group {
    responses: Vec<(usize, Value)>,
}

struct StreamGroup {
    group: Group,
    index: usize,
}

struct Emission {
    request: Option<RequestData>,
    status: u32,
    detail: Option<Value>,
    kind: ResponseKind,
}

impl Emission {
    fn unary(request: Option<LogicalRequest>, status: u32, detail: Option<Value>) -> Self {
        Self {
            request: request.map(RequestData::Owned),
            status,
            detail,
            kind: ResponseKind::Unary,
        }
    }
}

enum ResponseKind {
    Unary,
    StreamMessage(usize),
    StreamFinal(usize),
}

enum RequestData {
    Owned(LogicalRequest),
    Shared(Arc<LogicalRequest>),
}

impl AsRef<LogicalRequest> for RequestData {
    fn as_ref(&self) -> &LogicalRequest {
        match self {
            Self::Owned(request) => request,
            Self::Shared(request) => request,
        }
    }
}

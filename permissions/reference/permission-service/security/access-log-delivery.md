# Access-log delivery — security assumptions

This document records the deliberate design decisions behind how the service writes its logs, including the API
access log, to stdout, so reviewers do not re-open settled questions. The access log is the service's audit trail of
who asked what. The attack surfaces it covers are gaps in that trail: records that are dropped under load, records
that are lost when the process stops, records that are split or interleaved so they no longer describe one call, and
memory a caller can make the service hold for records it has not written yet.

## Scope

- **Producer:** `configure_tracing`, `log_writer`, `LOG_WRITER_QUEUE_CAPACITY`, `AccessLogLayer`,
  `append_envelope_lines`, and `Tracing` in `crates/permission-service/src/traces.rs`; `emit_access`,
  `access_lines`, `emit_structured`, and `MAX_ACCESS_EVENT_BYTES` in `crates/permission-service/src/access_log.rs`;
  `run_service` and `start_service` in `crates/permission-service/src/main.rs`. `run_service` holds the `Tracing`
  value for the life of the process, and `start_service` returns every startup failure to it instead of calling
  `std::process::exit`.
- **Dependency:** the non-blocking writer of [`tracing-appender`](https://docs.rs/tracing-appender/0.2.5/tracing_appender/non_blocking/index.html)
  0.2.5.
- **Consumers:** the container runtime that reads the container's stdout, and the log pipelines that collect access
  records for audit and troubleshooting.

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Writer | One background thread writes every log record to stdout | Request threads no longer wait for each write, so a slow stdout reader does not stall request handling record by record. |
| Queue full | Loggers wait for room (`lossy(false)`); no record is dropped | An audit record is never discarded to keep the service fast. |
| Queue size | 2,048 events (`LOG_WRITER_QUEUE_CAPACITY`) | The queue counts events, not bytes. |
| Access event size | With structured logging, at most 32 KiB plus one record (`MAX_ACCESS_EVENT_BYTES`) | Together with the queue size, keeps the memory held for unwritten access records to about 64 MiB of payload when records are small. This is not a hard cap: an event can exceed 32 KiB by one record, which the request size limits bound; see [Accepted trade-offs](#accepted-trade-offs). |
| Records of one call | With structured logging, one event when they fit in 32 KiB, otherwise several in order; with pretty logging, one event per record | Records within an event stay consecutive; events of a large call may be separated by other output. `request.index` gives the order within a call; grouping the records of concurrent calls needs a correlation header, as the access-log specification states. |
| Normal shutdown and startup failure | The writer gets about one second to write the queued records | Startup errors and the last records of a terminating pod are written unless the backlog is larger than that. |
| Process killed or crashed | Records still queued are lost | Accepted; see [Accepted trade-offs](#accepted-trade-offs). |

## Trust boundaries

- **Trusted:** the container runtime and log pipeline that read stdout. The service cannot make them durable; it only
  controls what it hands over and in what order.
- **Untrusted:** request content. It reaches a record only through the encoder, which escapes every string, so a
  value with a newline cannot start a new log line or split a record. Its size is limited by the request body limits,
  so one record can still be large, for example a batch of long policies.
- **Deployment assumption:** stdout is read continuously. If the reader stops, the queue fills and request handling
  waits, as it did when each record was written on the request thread.

## Threat model

The realistic risks are load, from legitimate traffic or an attacker, that outpaces the log pipeline; large requests
that would make the service buffer large amounts of log data; and process termination at an arbitrary moment.

Goals:

- Load never causes access records to be dropped silently.
- The memory held for unwritten access records has a stated bound, whatever the size of the requests.
- The records of a call that fits in one event reach stdout consecutively, never interleaved with other output.
- A startup error is not lost because the process exited before the writer ran.

Non-goals:

- Durable delivery across a crash or `SIGKILL`. A write to stdout carries no acknowledgment that the log pipeline
  stored the record.
- Isolating request latency from a stalled log pipeline. A full queue makes requests wait; that is the price of not
  dropping records.

## Design and rationale

**Decision: write logs on a background thread with a bounded queue.** Writing one record per `println!` on the
request thread made every API call take the global stdout lock and make one write per record, and the call waited for
it before responding. `configure_tracing` builds one writer with `log_writer`, shared by the formatter layer and
`AccessLogLayer`, so all log lines keep their relative order. The writer thread coalesces queued events into writes of
up to 64 KiB and flushes whenever the queue is empty, so a quiet service still writes each record at once.

**Decision: never drop records; wait instead.** `log_writer` sets `lossy(false)`, so when the queue is full a logger
blocks until the writer catches up. The crate's default would drop records instead. Dropping trades audit completeness
for latency, and an attacker could use load to hide requests from the log.

**Decision: write a call's records together, in bounded events.** `access_lines` builds the records of a call once,
and `emit_structured` encodes them into as few events as it can, starting a new event once one holds 32 KiB.
`AccessLogLayer` wraps the records of an event in their envelopes (`append_envelope_lines`) and hands them to the writer
in a single write, which the writer queues as one message and writes before the next, so the records of an event are
never interleaved with other output. A single event per call would keep large calls contiguous too, but one batch can
hold tens of thousands of records, and the writer would then hold an unbounded amount of memory per queued event.

**Decision: bound the queue by events and the events by size.** The writer counts queued messages, not lines or bytes.
`LOG_WRITER_QUEUE_CAPACITY` times `MAX_ACCESS_EVENT_BYTES` is the memory budget for queued access records, about
64 MiB of payload, before envelopes and other log events. A record is never split, so an event can exceed 32 KiB by
one record; the worst case is therefore 2,048 times 32 KiB plus the largest record.

**Decision: flush before every exit.** `Tracing` owns the writer's `WorkerGuard`, which gives the writer thread time
to write the queued records when it is dropped. `std::process::exit` skips that, so every startup step in
`start_service` returns its failure as an error message, which `run_service` logs before it returns a failure exit code
and drops `Tracing`. The startup helpers it calls (`create_database_pool`, `load_url_remapper`, `set_system_policies`,
`set_system_metadata`) return errors the same way.

## Accepted trade-offs

- **Records queued at a crash are lost (accepted).** A panic that aborts the process, an out-of-memory kill, or
  `SIGKILL` loses the records still in the queue.
- **The flush on exit is time-limited (accepted).** As the crate's `WorkerGuard` implements it, the guard waits up to
  100 ms to queue its shutdown signal behind the pending events, then up to one second for the writer thread to reach
  it. A backlog that takes longer to write is lost. When the queue is still full after 100 ms, the guard gives up
  without waiting and prints a plain-text `Failed to send shutdown signal to logging worker` line. Graceful shutdown
  drains requests before this point, so the queue is normally short.
- **The records of one event share one timestamp (accepted).** The envelope timestamp is taken once per event, when its
  records are written. Readers order the records of a call by `request.index`, as the access-log specification
  requires.
- **Events of a large call may be separated (accepted).** A call whose structured records exceed 32 KiB is written as
  several events, and lines of other calls may appear between them. `request.index` restores the order within a
  call, but records carry no call identifier, so when two concurrent calls are split, their events can be told apart
  only by a correlation header. The access-log specification already makes grouping the records of a call depend on
  mapping a gateway correlation header, such as `x-request-id`, through `observability.logging.access.headers`; the
  service adds no identifier of its own, so the record format stays unchanged.
- **One oversized record can exceed the event budget (accepted).** `emit_structured` checks the 32 KiB limit after it
  appends a record, and never splits a record, so an event holds up to 32 KiB plus one whole record. Most records are
  small, because the fields they copy are length-limited, such as the principal `sub` and the resource id. Handlers
  record `params` before validation, though, so a request that validation later rejects is logged with its values
  at full length: for example the policy text of a policy write longer than 65,535 characters, or an oversized
  resource id. Such a record is limited only by the request size limits: 2 MB for a REST body, and
  `grpc.tonicMaxDecodingMessageSize` (4 MiB by default) for a gRPC message. With a stalled
  reader, a queue full of such events could hold several GiB, so the 64 MiB figure is a budget for typical traffic,
  not a hard cap. Truncating oversized records would bound memory strictly but change the logged content, so records
  are kept whole.
- **A stalled stdout reader still stalls requests (accepted).** Once the queue is full, requests wait for the writer,
  the same behavior as before this change, delayed by the queue.

## Tests that lock this in

In `crates/permission-service/src/traces.rs`:

- `access_layer_writes_all_records_of_a_call_in_one_write`: a three-record call is one write of three envelope lines
  with one timestamp and `request.index` 0 to 2.
- `access_layer_splits_a_large_call_into_bounded_writes`: a call larger than 32 KiB is written as several events, each
  below the limit before its last record, with every record in order.
- `envelope_lines_wrap_each_access_object`: every record gets its own envelope line, and a newline inside a value stays
  escaped.
- `log_writer_flushes_queued_events_on_drop`: dropping the guard writes the queued events.
- `log_writer_waits_instead_of_dropping_when_the_queue_is_full`: with a blocked output, a logger waits once the queue is
  full, and every event is written after the output resumes.

In `crates/permission-service/src/access_log.rs` and `crates/permission-service/src/tests.rs`:

- `structured_line_has_published_key_order` and `call_level_line_without_operation_omits_operation_and_request`: the
  exact compact JSON of access records.
- `test_startup_returns_invalid_access_log_configuration_as_error`, `test_unreadable_url_remapper_file_is_an_error`,
  `test_invalid_url_remapper_rule_is_an_error`, `test_missing_postgres_password_file_is_an_error`, and
  `test_system_policy_failures_are_errors`: startup failures are returned as errors instead of exiting.

## See also

- [security/access-log-filtering.md](access-log-filtering.md) — which calls produce access records.
- [tracing-appender 0.2.5 non-blocking writer](https://docs.rs/tracing-appender/0.2.5/tracing_appender/non_blocking/index.html)
  — queue capacity, `lossy`, and `WorkerGuard` flushing.

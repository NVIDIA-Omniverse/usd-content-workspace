# Access-log operation filter — security assumptions

This document records the deliberate design decisions behind the access-log operation filter
(`observability.logging.access.operations.include` / `.exclude`), so reviewers do not re-open settled questions. The
filter lets an administrator narrow the API access log, which is the service's audit trail of who asked what. The
attack surfaces it covers are gaps in that audit trail: requests that go unrecorded because of a misconfiguration,
and requests an attacker could keep out of the log.

## Scope

- **Producer:** `AccessLogArgs` (`include_operations`, `exclude_operations`, `operation_filter`, `known_operations`),
  `AccessLogConfig::logs`, `OperationFilter`, and `operations::ALL` in `crates/permission-service/src/access_log.rs`;
  `run_service` in `crates/permission-service/src/main.rs`, which resolves the filter once at startup;
  `access_log_middleware` in `crates/permission-service/src/http/middlewares/access_log.rs` and
  `GrpcAccessLogService::call` in `crates/permission-service/src/grpc/access_log.rs`, which apply it per call.
- **Chart:** the `observability.logging.access.operations` values in `helm/permission-service/values.yaml` and the
  `ACCESS_LOG_INCLUDE_OPERATIONS` / `ACCESS_LOG_EXCLUDE_OPERATIONS` env vars and render-time checks in
  `helm/permission-service/templates/deployment.yaml`.
- **Consumers:** administrators and the log pipelines that read access records for audit and troubleshooting.

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Default | Both lists empty: every qualifying call is logged | Enabling access logs without touching the filter gives the full audit trail. |
| Who controls the filter | Deployment configuration only (Helm values or env vars) | Callers cannot influence which operations are logged. |
| What selects a call | The `operation` name the service resolves from the matched route or gRPC method | The name is derived by the service, never read from a header or the request body. |
| Unknown names | Startup fails with an error that names the entry, when access logging is enabled | A typo cannot silently drop or keep operations. |
| Both lists set | Helm rendering fails; startup fails when access logging is enabled | The intent of a combined configuration is ambiguous, so it is rejected instead of guessed. |
| Requests without an operation | Always logged | Unknown routes, unsupported methods, and unknown gRPC methods stay visible whatever the filter says. |
| Infrastructure endpoints | Never logged, filter or not | The filter can only remove records, never add them. |

## Trust boundaries

- **Trusted:** the deployment configuration. Whoever can change the Helm values can already disable access logs
  entirely with `observability.logging.access.enabled`, so the filter grants no new power.
- **Untrusted:** every request. The request path and gRPC method only select the matched route, and the service maps
  that route to an operation name from a fixed table; a request cannot choose or spoof its operation.
- **Deployment assumption:** the access log is not the only security control. Authentication and authorization are
  enforced whether or not a call is logged, so a filtered-out operation is still protected, just not recorded.

## Threat model

The realistic risks are an administrator who narrows the log more than intended, and an attacker who probes the
service and hopes to stay out of the audit trail.

Goals:

- A misspelled operation name or an ambiguous configuration never starts a service with a log that differs from
  what the administrator wrote.
- A request that matches no business endpoint is always recorded, so scanning and probing remain visible under any
  filter.
- A call is either fully logged or not logged at all, so a filtered log never holds partial, misleading records.

Non-goals:

- Keeping records of operations the administrator excluded. Excluding an operation also drops its rejected calls,
  for example `401` responses; that is the requested behavior.
- Protecting the filter configuration itself; that is the job of the deployment's access control on Helm values.

## Design and rationale

**Decision: filter by operation name, not by route or method.** The operation name is the same across REST, gRPC,
and API versions, so one entry covers every way to reach an operation. Filtering by route would let a call reach an
excluded operation's records through another API version or transport, or slip past an include list the same way.

**Decision: reject unknown names at startup.** `known_operations` checks every entry against `operations::ALL`, and
`run_service` stops the service when the check fails. Ignoring an unknown name would turn a typo in an include list
into a log with no business records, and a typo in an exclude list into a log that keeps what the administrator
meant to drop. The check runs right after tracing starts, before the IdP and the database are contacted, so it is
not hidden by their failures and does not repeat their initialization on every restart. It runs only when access
logging is enabled; a disabled service writes no records, so the filter has nothing to protect. A unit test asserts
that `operations::ALL` equals the operations of the business routes, so the set cannot drift from the routes.

**Decision: at most one list.** The Helm template `fail`s when both lists are non-empty, and `operation_filter`
returns an error for a configuration that bypasses the chart. The template also fails, with a message that names the
value, when a list is not a list of strings or an entry contains a comma, so a malformed value never reaches the
service as a different filter. Combining the lists would need a precedence rule that
operators would have to remember; rejecting it removes the ambiguity.

**Decision: requests without an operation are always logged.** These are unknown routes, unsupported methods, and
unknown gRPC methods: typical scanner and probing traffic. `AccessLogConfig::logs` returns `true` for them under every
filter, so an include list of a few business operations cannot hide reconnaissance.

**Decision: decide once per call, before the collector is installed.** The REST middleware and the gRPC layer resolve
the operation, call `AccessLogConfig::logs`, and skip the request-scoped collector when it returns `false`. No
handler can then emit a partial record for a filtered-out call, and filtered calls cost no logging work.

## Accepted trade-offs

- **An excluded operation's rejected calls are not logged.** A call that fails authentication or authorization
  before its handler runs still reports its operation, so excluding an operation also drops its `401` and `403`
  records. Keeping them would require a second filter dimension (status), which the specification does not define.
  Status: accepted.
- **An include list hides the operations it does not name.** This is the purpose of an include list. Administrators
  who need a complete audit trail leave both lists empty. Status: accepted.
- **A disabled service does not check the filter.** A typo set while access logging is off surfaces only when it is
  switched on. The service then refuses to start instead of logging with a wrong filter, so the failure is closed.
  Status: accepted.

## Tests that lock this in

In `crates/permission-service/src/access_log.rs`:

- `no_operation_lists_log_every_operation`, `include_list_logs_only_listed_and_unmatched_operations`,
  `exclude_list_drops_listed_operations_only`, `empty_operation_list_value_is_no_list`
- `unknown_operation_is_rejected_with_its_name`, `operation_names_match_case_sensitively`,
  `both_operation_lists_are_rejected`, `operation_filter_is_ignored_when_disabled`
- `disabled_logs_nothing`, `operation_names_are_unique_and_comma_free`

Coverage of the operation set:

- `every_business_route_maps_to_its_openapi_operation_id` in
  `crates/permission-service/src/http/middlewares/access_log.rs`
- `permission_methods_report_known_operations` and `unknown_methods_and_services_have_no_operation` in
  `crates/permission-service/src/grpc/access_log.rs`

## See also

- `docs/service/docs/access-logs.md` — the access-log specification, including the operation filter.
- `crates/permission-service/src/access_log.rs`, `helm/permission-service/templates/deployment.yaml`

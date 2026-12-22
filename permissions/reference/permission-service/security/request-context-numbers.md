# Request context numbers — security assumptions

This document records the deliberate design decisions behind how numbers in the caller-supplied authorization
`context`, principal `info`, and resource `data` are converted for Cedar, so reviewers do not re-open settled
questions. It covers one attack surface: a number whose type or value changes during conversion, so that a policy
condition sees a different value than the caller sent, or fails to evaluate and is skipped.

## Scope

- **Producer:** `crates/permission-core/src/lib.rs` (`parse_context`, `whole_numbers_as_integers`,
  `whole_number_as_integer` for `context`; `create_entity_attrs` and `create_restricted_expression` for principal `info` and resource `data`) for both APIs;
  `crates/permission-service/src/grpc/authorization.rs`
  (`to_principal`, `to_serde`, `value_to_json`, `number_to_json`, `to_resource`) for
  the gRPC conversion of `google.protobuf.Struct` values.
- **Consumers:** `authorize` and `authorize_batch` in `crates/permission-service/src/service/authorization.rs`,
  which evaluate every candidate policy with the request context, and the diagnostics endpoints.
- **Upstream dependencies:** Cedar 4.4.1 (`cedar-policy`), whose JSON context parser maps JSON numbers only to
  `Long` (`cedar-policy-core-4.4.1/src/entities/json/value.rs`); `serde_json`, which parses a number with
  a fraction, an exponent, or `-0` as a float (`serde_json-1.0.151/src/de.rs` for `-0`).

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Whole numbers in any notation (`54`, `54.0`, `1e2`, `-0`) | Converted to Cedar `Long` on both APIs | One rule for REST and gRPC; a whole value has the same type regardless of how the client serialized it. |
| Signed 64-bit range | Enforced; values outside it are not converted and Cedar rejects them | Cedar `Long` is signed 64-bit; out-of-range values are never clamped or wrapped. |
| Non-integer numbers (`54.32`) | Not converted; Cedar rejects the context | Cedar has no floating-point type. Converting to `decimal` or rounding is deferred (see trade-offs). |
| Single checks with an unsupported number | `400 Bad Request` / `INVALID_ARGUMENT` once a policy is evaluated | Fail closed with a client error. |
| Batch checks with an unsupported number | Each action evaluated with that context is denied | Existing batch error handling (`authorization.rs`); fail closed per action. |
| gRPC NaN and infinity in `context`, principal `info`, or resource `data` | `INVALID_ARGUMENT` before evaluation, on both RPCs | Previously replaced with `0`, which silently changed the value a policy compared against. |
| Whole numbers in principal `info` and resource `data` (`54`, `54.0`, `1e2`, `-0`) | Converted to Cedar `Long` on both APIs, with the same range check as `context` | gRPC carries every `Struct` number as a double; without the conversion every gRPC number was dropped, and a `forbid` comparing it was skipped while REST denied the same request. |
| Non-integer and out-of-range numbers in principal `info` and resource `data` | Left out of the entity; never rounded, clamped, or wrapped | A missing attribute makes a policy that reads it fail to evaluate and be skipped (see trade-offs). |

## Trust boundaries

- **Untrusted:** every value in the request `context`, principal `info`, and resource `data`, on both APIs.
- **Trusted:** the operator-authored Cedar policies that read those values.
- **Deployment assumptions:** none beyond the general authenticated API surface described in `SECURITY.md`.
- **Consequences when the conversion is wrong:** a value that silently changes (NaN to `0`) can make a `forbid`
  condition such as `context.risk > 0` stop matching, allowing a request that should be denied. A value whose
  Cedar type depends on its notation would make a policy fail to evaluate, and the service skips policies that
  fail to evaluate (`authorization.rs`), so a `forbid` would also be skipped.

## Threat model

- **Attacker:** an authenticated caller who controls the request body and wants a `forbid` to stop matching.
- **Goals:** no caller-supplied number is silently replaced with a different value; a whole value always reaches
  Cedar with the same type; unsupported numbers fail closed.
- **Non-goals:** supporting non-integer numbers in policies; protecting policies that compare a context value
  against the wrong type (a policy-authoring error).

## Design and rationale

- **Decision: convert whole-valued floats to `Long` in `parse_context`, for both APIs.** JSON does not
  distinguish `54` from `54.0`, many client libraries choose either form, and gRPC sends every number as a double.
  Converting in the one function every evaluation path uses keeps the type stable regardless of client or API.
  The range check (`n >= i64::MIN as f64 && n < i64::MAX as f64`) makes the cast exact; `i64::MAX as f64` rounds
  up to 2^63, hence the strict upper bound.
- **Decision: apply the same whole-number conversion to principal `info` and resource `data`.**
  `create_restricted_expression` (`lib.rs`) converts each number with `whole_number_as_integer` before
  keeping it as a `Long`, so an attribute has the same value and type on REST and gRPC. Without it, a gRPC
  whole number reached Cedar as a float, was dropped, and a `forbid` such as
  `resource.metadata.size > 1073741824` failed to evaluate and was skipped (`authorization.rs`),
  allowing a request that REST denied.
- **Decision: reject NaN and infinity on gRPC instead of coercing them.** `google.protobuf.Struct` forbids these
  values (`number_value` "Must not be `NaN`, `Infinity` or `-Infinity`" in the official
  [`struct.proto`](https://github.com/protocolbuffers/protobuf/blob/main/src/google/protobuf/struct.proto)), so a
  request carrying one is malformed. REST cannot carry them because JSON has no syntax for them.
- **Decision: leave non-integer numbers unsupported.** Mapping them to Cedar `decimal` by value would give a
  field a different type from request to request (`54` as `Long`, `54.5` as `decimal`); comparing the two is an
  evaluation error, and the skipped `forbid` above would follow.

## Accepted trade-offs

- **Non-integer numbers are rejected (accepted).** Clients cannot send decimal values such as coordinates in
  `context` until a type-stable mapping is designed.
- **Batch endpoints deny per action instead of rejecting the request (accepted).** This is the existing batch
  behavior for any evaluation error and fails closed.
- **Principal `info` and resource `data` still drop non-integer and out-of-range numbers (open).** Unlike
  `context`, these are not rejected: `create_restricted_expression` (`lib.rs`) leaves the number out, so
  a policy that reads it fails to evaluate and is skipped, and a `forbid` comparing it does not apply. Rejecting
  them instead would change the behavior of requests that carry such numbers in attributes no policy reads, and
  needs a separate decision. Whole numbers are no longer affected.
- **The evaluation cache keys `54` and `54.0` separately (accepted).** Both produce the same decision; the cost is
  an extra cache entry.

## Tests that lock this in

- `crates/permission-core/src/tests.rs`: `test_evaluate_policy_context_whole_numbers`,
  `test_evaluate_policy_context_signed_64_bit_limits`, `test_evaluate_policy_context_rejects_unsupported_numbers`,
  `test_evaluate_policy_attribute_whole_numbers`, `test_evaluate_policy_forbid_on_whole_number_attributes`,
  `test_evaluate_policy_attribute_unsupported_numbers_are_not_converted`.
- `crates/permission-service/src/grpc/authorization.rs`: `finite_numbers_are_converted`,
  `non_finite_numbers_are_rejected`, `non_finite_numbers_are_rejected_in_nested_values`,
  `whole_number_context_is_evaluated`, `whole_number_attributes_are_evaluated`,
  `check_permission_enforces_whole_number_attributes`, `check_permission_batch_enforces_whole_number_attributes`.

## See also

- `docs/service/docs/policy-evaluation.md`, "Numbers in context" and "Numbers in principal and resource
  attributes".
- `docs/api/docs/rest-api.md` and `docs/api/docs/grpc.md`, the `context` field rules.
- Cedar [data types](https://docs.cedarpolicy.com/policies/syntax-datatypes.html) and
  [operators](https://docs.cedarpolicy.com/policies/syntax-operators.html) references.

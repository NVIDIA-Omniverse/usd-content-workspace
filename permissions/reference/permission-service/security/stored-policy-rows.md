# Stored policy rows — security assumptions

This document records the deliberate design decisions behind how the PostgreSQL backend reads policy rows that the
API never writes, so reviewers do not re-open settled questions. It covers one attack surface: a stored row whose
text or hash is missing or unusable, and whether authorization skips it, evaluates it, or fails.

## Scope

- **Producer:** `PostgresPolicyStorage::read_row`, `read_row_for_evaluation`, `read_upsert_row`,
  `read_policy_text`, and `legacy_policy_hash` in `crates/permission-db/src/postgres.rs`.
- **Consumers:** every PostgreSQL read that returns policies: authorization and diagnostics
  (`get_policies`, `get_policies_batched`), `GET /v1beta/policies/` (`get_policies_paginated`),
  `GET` and `DELETE /v1beta/policies/{id}` (`get_policy_by_id`), the order lookup (`get_policies_by_hashes`), and
  the rows returned by policy writes.
- **Upstream dependencies:** the `policies` table. Its `policy` and `policy_hash` columns are nullable: `policy` since
  the table was first created, and `policy_hash` because it was added later without a backfill.

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Row without `policy_hash` | Read with the hash computed from its text, the same way writes derive it | Rows stored before the column existed are listed, fetched, and evaluated like any other. |
| Row without `policy_hash` whose text is not valid Cedar | Listed with an empty hash and a `warn` log naming the policy; every authorization request that selects it fails with `400` / `INVALID_ARGUMENT` | The row cannot be evaluated, and skipping it could drop a `forbid`. |
| Row whose text is `NULL` | Every read that returns it fails with an internal storage error that names the policy: `500` / `INTERNAL` for authorization, listing, lookup, and delete, and for a write or a startup seed of the same text while the row keeps its hash. Authorization errors and the log name the policy; the policy endpoints return their fixed messages | The row cannot be evaluated or shown; failing the read keeps the decision fail-closed without panicking the storage task. |
| Rows the read does not return | Unaffected | Requests that do not select the row keep working. |

## Trust boundaries

- **Trusted:** the contents of the `policies` table. Only the service writes it through its API, and every API write
  stores a non-empty, normalized policy text and its hash.
- **Deployment assumption:** nobody edits the `policies` table with direct SQL except to repair it. A row with a
  `NULL` text or invalid Cedar can only come from such an edit or from a release before the hash column existed.
- **Consequence when the assumption is violated:** a `NULL` or invalid row with broad scopes, for example a global
  one, fails every authorization request that selects it until an operator removes or repairs it. A `NULL`-text row
  that keeps its hash also fails writes of the same text and stops a startup whose initial policies contain that
  text. The service does not guess what the row meant.

## Threat model

The realistic risk is not an external attacker, who cannot write the table, but a damaged or hand-edited row.

Goals:

- A stored policy that cannot be evaluated never makes the service allow a request it would otherwise deny.
- A damaged row never panics a request or the storage runtime, and the error names the row so an operator can
  find it.

Non-goals:

- Repairing damaged rows automatically. The service cannot know their intended text.
- Keeping requests that select a damaged row working.

## Design and rationale

**Decision: fail a read that returns a row whose text is `NULL`.** `read_policy_text` reads the column as an
optional string and returns a `StorageErr` of kind `Internal` naming the policy when it is `NULL`. Before,
`read_row` and `read_row_for_evaluation` read it as a required string, and `tokio_postgres::Row::get` panics when
a value cannot be converted ([tokio-postgres 0.7.18 `Row::get`](https://docs.rs/tokio-postgres/0.7.18/tokio_postgres/row/struct.Row.html#method.get)),
so one such row panicked the storage task of every request that read it. The request already failed with an
internal error, because the panic surfaced as a task join error; the error now names the policy instead of
carrying the panic message. Skipping the row instead was rejected: a skipped `forbid`
fails open, and the row's scopes alone do not say whether it was a `permit` or a `forbid`.

**Decision: do not add `NOT NULL` to `policies.policy`.** Adding the constraint at startup would scan the whole
table on the first start and take an `ACCESS EXCLUSIVE` lock on the hot `policies` table on every start
([ALTER TABLE](https://www.postgresql.org/docs/17/sql-altertable.html)), and would stop startup while a damaged
row exists. Failing the reads that return the row keeps every request that does not read it working; a startup
stops only when an initial policy has the text of a damaged row that kept its hash.

**Decision: compute a missing hash, and keep a row whose text is not valid Cedar.** `legacy_policy_hash`
canonicalizes the stored text like a write. When the text cannot be parsed, it logs a warning naming the policy and
uses an empty hash, so listing and lookup still show the row for an operator, while evaluation fails the requests
that select it.

## Accepted trade-offs

- **A damaged row cannot be deleted through the API.** `DELETE /v1beta/policies/{id}` reads the row first to check
  its order, so a row whose text is `NULL` fails with `500`. Operators remove it with SQL
  (*Database configuration → Policy Records Edited Outside the API*). Status: accepted; such rows only come from
  direct SQL.
- **Finding `NULL` rows scans the table.** No index covers `policy IS NULL`, so the operator query reads the whole
  table. Status: accepted; it is a one-off repair query.

## Tests that lock this in

- `crates/permission-db/src/tests.rs`: `test_policy_without_text_fails_reads_instead_of_panicking`,
  `test_policy_with_hash_and_without_text_fails_writes_of_its_text`,
  `test_legacy_policy_without_hash_is_listed_and_read_by_id`,
  `test_legacy_policies_without_hash_are_returned_for_evaluation`, and
  `test_legacy_policy_with_unparseable_text_is_read_with_empty_hash`.
- `crates/permission-service/src/tests.rs`: `test_policy_without_text_fails_requests_with_internal_error`,
  `test_authorization_applies_legacy_permit_without_hash`, and
  `test_authorization_fails_for_unparseable_legacy_policy`.

## See also

- `crates/permission-db/src/postgres.rs`
- [security/policy-order-guard.md](policy-order-guard.md) — why a row without a hash is never matched by a write.
- [tokio-postgres 0.7.18 `Row::get` and `Row::try_get`](https://docs.rs/tokio-postgres/0.7.18/tokio_postgres/row/struct.Row.html)

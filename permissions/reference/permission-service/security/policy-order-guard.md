# Policy order guard — security assumptions

This document records the deliberate design decisions behind exposing a policy's `order` to the
`permissions:edit` meta-permission check, so reviewers do not re-open settled questions. It covers one attack
surface: a caller who may edit some policies using create, update, or delete to place, move, or remove a policy
in a low `order` group that administrators meant to reserve. Low groups are evaluated first, and the first
matching group decides a request, so a policy in a reserved group can override every policy below it.

## Scope

- **Producer:** `build_edit_context` in `crates/permission-service/src/service/authorization.rs`
  adds `order` to the `permissions:edit` context.
- **Consumers:** the policy write handlers in `crates/permission-service/src/http/policies.rs`:
  - `PUT /v1beta/policies/`: resolves the order, looks up the stored policy by canonical hash, checks
    every touched order, and passes the looked-up order to storage as the expected order.
  - `PUT /v1beta/policies/batch/`: the same per item, with one expected order per item.
  - `DELETE /v1beta/policies/{id}`: checks the stored order and deletes only if it is unchanged.
  - Helpers `existing_policy_orders`, `ensure_policy_can_be_replaced`, and `touched_orders`.
- **Storage:** conditional writes in `crates/permission-db/src/postgres.rs`:
  - `add_policy`, `add_policy_batch` through `upsert_policy_batch` and `lock_and_verify_orders`, and
    `remove_policy`.
  - The config-file backend is read-only and rejects every write (`crates/permission-db/src/config_file.rs`).
- **Order floor:** `MIN_POLICY_ORDER` (`0`) in `crates/permission-db/src/lib.rs`, enforced by
  `PutPolicyPayload::order` (`policies.rs`), `default_policy_order` (`crates/permission-service/src/config.rs`),
  and `deserialize_policy_order` for initial and config-file policies (`crates/permission-db/src/config_file.rs`).
- **Upstream dependencies:** Cedar context parsing without a schema (`Context::from_json_value`,
  `crates/permission-core/src/lib.rs`), and PostgreSQL 17 `INSERT ... ON CONFLICT`, row locking, and Read
  Committed semantics.

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| `context.order` on create | Requested `order`, or `config.defaultPolicyOrder` when omitted | A guard sees the order the policy will actually be stored at. |
| `context.order` on update | Stored order and requested order; both checks must allow. One check when equal. | Moving a reserved policy out of its group, or another policy into it, both require permission for the reserved order. |
| `context.order` on delete | Stored order | Removing a reserved policy requires permission for its order. |
| Value type | JSON integer, which Cedar parses as `Long` | `context.order < 100` compares numbers, not strings. |
| Minimum `order` | `0` on every path that sets an order: create, update, batch, `config.defaultPolicyOrder`, initial policies, and the config-file backend | Group `0` is the first group evaluated, so no policy can be placed ahead of it. |
| Write consistency | Every write is conditional on the order that was checked; a mismatch writes nothing and returns `409 Conflict` | The authorization decision applies to the state that is actually changed. |
| Error precedence on single `PUT` | Parse and validation errors (`400`) before `permissions:edit` (`403`) | The check needs the canonical hash and resolved order, which exist only after parsing. |
| System policies | Never updated or deleted through the API, independent of meta-permissions | Guards defined as initial policies cannot be removed by any API caller. |

## Trust boundaries

- **Trusted:** operators who write initial policies (`database.init.policies` in Helm, or the policies file), and
  callers that the meta-permissions in force allow to edit a given order.
- **Untrusted:** API callers with a partial `permissions:edit` grant. They control the policy text and the
  `order` field, and may race their own requests against each other or against other callers.
- **Deployment assumptions:**
  - The guard is stored at an `order` no higher than the `permissions:edit` permits it restricts. Meta checks
    are evaluated in order groups, and within one group a matching `forbid` wins because meta checks always use
    the `forbid` priority (`authorization.rs`).
  - The guard and the administrator grant it exempts are initial (system) policies.
- **Consequences when violated:**
  - A guard stored in a higher group than a broad permit never runs; the permit decides first.
  - A guard stored through the API is protected only by the meta-permissions in force. If its own order is
    below the threshold it protects itself; otherwise any caller allowed to edit its order can delete it.

## Threat model

The realistic actor is an authenticated caller with a `permissions:edit` grant that a guard restricts, for
example `forbid ... when { context.order < 100 } unless { principal in Group::"permission-admins" }`.

Goals:

- **No placement:** the caller cannot create a policy below the threshold, including through the default order.
- **No demotion:** the caller cannot re-`PUT` the text of a reserved policy with a higher order. Before this
  change only the requested order was checked, so moving an administrator's `forbid` from order `0` to `500` was
  allowed. A `permit` at order `100` then evaluated first and overrode it.
- **No promotion:** the caller cannot move one of their policies into a reserved group.
- **No removal:** the caller cannot delete, or overwrite the comment of, a reserved policy.
- **No race:** the caller cannot pass the check against one state and write against another.
- **No negative order:** the caller cannot create or update a policy with an order below `0`, which would be
  evaluated ahead of group `0`, where initial policies and default-order policies are stored.

Non-goals:

- Restricting policies by any attribute other than those in the `permissions:edit` context.
- Making a concurrent change to the guard policies themselves take effect atomically for in-flight requests.
  Such changes propagate like any other policy change.

## Design and rationale

**Decision: check every order an operation touches.** A guard written in terms of `context.order` alone then
means what it reads as. The rejected alternative was a separate `context.previous_order`: a guard that forgot to
test it would allow demotion, and that mistake is easy to make and hard to notice. Updates run the check once
per distinct order (`touched_orders`, `policies.rs`), and every check must allow.

**Decision: look up the stored order by canonical hash.** An update is a re-`PUT` of the same canonical text,
and storage dedups by the MD5 of the canonical text. The handler takes the same hash from the normalized policy
(`process_policy`, `policies.rs`), whether or not validation is enabled, and reads the stored order with
`get_policies_by_hashes` before the check.

**Decision: make every write conditional on the checked order (compare-and-swap).** Without it, another
request could change the policy between the lookup and the write, and the write would apply to a state that was
never authorized. The client-facing contract is unchanged: no new request fields, and a new `409 Conflict` that
clients retry.

- **Single `PUT`.** The upsert's `ON CONFLICT DO UPDATE` runs only when the stored order still equals the
  expected one (`postgres.rs`, `IS NOT DISTINCT FROM`). An expected order of `NULL` means the policy must
  not exist yet, and `1 IS NOT DISTINCT FROM NULL` is false
  ([comparison predicates](https://www.postgresql.org/docs/17/functions-comparison.html#FUNCTIONS-COMPARISON-PRED-TABLE)).
  A skipped update returns no row ([INSERT](https://www.postgresql.org/docs/17/sql-insert.html)); the handler
  then distinguishes a system policy (`403`) from a concurrent change (`409`). `ON CONFLICT DO UPDATE`
  is atomic under concurrency, and under Read Committed the condition is re-evaluated against the latest row
  version ([Read Committed](https://www.postgresql.org/docs/17/transaction-iso.html#XACT-READ-COMMITTED)).
- **Batch `PUT`.** One transaction locks the existing rows with `SELECT ... ORDER BY policy_hash FOR UPDATE`
  (`lock_and_verify_orders`), compares their orders with the expected ones, runs the upsert, and commits
  (`upsert_policy_batch`). Any mismatch
  returns before commit, and a dropped transaction rolls back
  ([tokio-postgres `Transaction`](https://docs.rs/tokio-postgres/0.7.18/tokio_postgres/struct.Transaction.html)),
  so nothing from the batch is written. `FOR UPDATE` locks only rows that exist
  ([locking clause](https://www.postgresql.org/docs/17/sql-select.html#SQL-FOR-UPDATE-SHARE)). An item that was
  absent at lock time and was inserted concurrently comes back as an update rather than an insert, and that
  rejects the batch with `409` (the `inserted_concurrently` check in `upsert_policy_batch`). A deadlock (SQLSTATE
  `40P01`) also maps to `409` (`map_policy_batch_write_error`), so
  the client retries instead of receiving `500`
  ([error codes](https://www.postgresql.org/docs/17/errcodes-appendix.html)).
- **Delete.** One statement deletes only a non-system row whose order equals the checked one, and reports
  whether the row exists and is a system policy (`remove_policy`). A mismatch on a non-system row returns `409`. A row
  that no longer exists returns success, which matches the endpoint's idempotent `204`.

**Decision: check the order of every batch item, including discarded duplicates.** Storage writes items with
the same canonical hash once, with the first item's order and comment (the `DISTINCT ON (hash)` step of
`upsert_policy_rows` in `postgres.rs`). The handler
still checks each item's requested and stored order (`policies.rs`), so a duplicate's order is checked
even though it is never written. The written order and the stored order are always among the checked ones, so
skipping the extra check would not weaken the guard; keeping it fails closed and rejects a request that names an
order the caller may not use, instead of silently accepting it.

**Decision: a policy removed before its write is treated as absent.** When the lookup found a policy that is
deleted before the write, the `PUT` inserts it at the requested order. The requested order was checked, so the
result is still an authorized state.

**Decision: reject orders below `0` at every entry point.** Every path that sets an order now enforces the same
floor:

- **API.** `order` carries `#[garde(range(min = MIN_POLICY_ORDER))]` (`policies.rs`). garde applies a rule to
  an optional field only when it is present ([garde 0.22.1, Handling Option](https://docs.rs/garde/0.22.1/garde/#handling-option)),
  so an omitted order still falls back to the default. Single and batch `PUT` validate the payload before any
  storage or authorization work, so a negative order returns `422` and nothing is written; a batch is rejected as
  a whole. An update is a re-`PUT` of the same text, so it is covered by the same check.
- **Default order.** `DEFAULT_POLICY_ORDER` uses a ranged clap parser (`default_policy_order` in `config.rs`,
  [clap 4.5.41 `RangedI64ValueParser`](https://docs.rs/clap/4.5.41/clap/builder/struct.RangedI64ValueParser.html)),
  so the service refuses to start with a negative default. Without it, an omitted order would bypass the API check.
- **Initial and config-file policies.** `PolicyEntry::order` is deserialized through `deserialize_policy_order`
  (`config_file.rs`), so the Postgres initial-policy loader and the config-file backend reject the file.

**Decision: system policies stay out of the compare-and-swap.** Loading initial policies passes no expected
orders (`postgres.rs`), and every API write still refuses to change a system policy. This is the
strongest guarantee available: a guard defined as an initial policy cannot be updated or deleted through the
API, whatever the meta-permissions say. An API policy with the same text as an initial policy becomes a system
policy on startup; see [security/system-policies.md](system-policies.md).

## Accepted trade-offs

- **`409 Conflict` under contention.** Concurrent writes to the same policy, or overlapping batches, may be
  rejected with `409` and must be retried. Status: accepted, as agreed for this change; clients must handle
  `409` anyway.
- **Validation before authorization on single `PUT`.** A caller without `permissions:edit` learns whether their
  policy text is valid before being denied. The same was already true for batch `PUT`. The text is the caller's
  own input, so this reveals nothing about stored policies. Status: accepted.
- **No `context.order` when deleting a missing policy.** The check runs without context, so a guard on
  `context.order` does not match. Nothing is deleted and the endpoint returns `204`. Status: accepted.
- **`created` relies on `xmax = 0`.** The batch's concurrent-insert check uses the existing `created` flag, which
  is derived from the undocumented `xmax` system column
  ([system columns](https://www.postgresql.org/docs/17/ddl-system-columns.html)). The documented replacement,
  `RETURNING (OLD IS NULL)`, requires PostgreSQL 18. Status: accepted; covered by the tests below.

- **No database constraint on `order`.** The `policies` table has no `CHECK ("order" >= 0)`; the floor is
  enforced only by the service. Rows written with a negative order before the floor existed are kept, still
  evaluate ahead of group `0`, and must be found and corrected by operators (for example, `GET /v1beta/policies/`
  and a re-`PUT` with a valid order, or a delete). Status: accepted; a constraint was considered and declined.
- **Policies stored without a canonical hash are not found by the order lookup.** Rows written before the
  `policy_hash` column existed keep `NULL` there; the service computes the hash from the text when it reads them
  (`read_row` and `read_row_for_evaluation` in `postgres.rs`), but `get_policies_by_hashes` and
  `lock_and_verify_orders` match `policy_hash = ANY($1)`, which never matches `NULL`, and the unique index treats
  `NULL`s as distinct ([CREATE INDEX](https://www.postgresql.org/docs/17/sql-createindex.html)), so
  `ON CONFLICT (policy_hash)` never fires for them. A re-`PUT` of such a policy's text is therefore a create: it is
  checked at the requested order only and inserts a new row, while the old row keeps its order and comment. This
  cannot demote or overwrite a reserved policy, because the old row is not changed; removing it still requires a
  `DELETE`, which checks its stored order. Status: accepted; filling the hashes would need a backfill of the
  `policies` table, which was declined. Operators replace such a row by re-submitting its text and deleting the
  old row (*Database configuration → Policies stored before version 0.0.51*).
- **A single `PUT` computes the canonical hash twice.** The handler takes the hash from `process_policy` for the
  order lookup and the `permissions:edit` check, and `PostgresPolicyStorage::add_policy` computes it again from
  the text it stores (`new_policy`, with `canonicalize_policy` and `md5_hex`), because the `PolicyStorage::add_policy`
  signature takes the text, not the hash. Batch `PUT` passes the hash from `process_policy` through
  `PolicyDbBatch` and computes it once. Both computations give the same hash for the same text
  (`test_process_policy_without_validation_hash_matches_stored_text` in `crates/permission-core/src/tests.rs`).
  If they ever differed, the write still could not reach an unchecked state: the conditional upsert updates a row
  with the recomputed hash only when its stored order equals the checked one and returns `409` otherwise, and
  when no row has that hash the policy is inserted at the requested order, which was checked. The cost is one
  more Cedar parse and canonicalization of the policy text per single-policy write. Status: accepted; passing the
  hash through would change the `PolicyStorage::add_policy` signature and all of its callers for a small saving.

Re-raise a finding here only if a write can change a policy's order, comment, or existence without a
`permissions:edit` check for every order involved, or if a write applies after the checked state changed.

## Tests that lock this in

- `crates/permission-service/src/tests.rs`:
  - `test_put_policy_order_guard_create`, `test_put_policy_order_guard_default_order_below_threshold`,
    `test_put_policy_order_guard_default_order_above_threshold`, and `test_put_policy_batch_order_guard_create`
    cover placement.
  - `test_put_policy_order_guard_protects_existing_low_order_policy` covers demotion, comment overwrite, and the
    batch path.
  - `test_put_policy_order_guard_updates_high_order_policy` covers promotion.
  - `test_put_policy_batch_order_guard_checks_discarded_duplicate_order` covers the order of a discarded batch
    duplicate.
  - `test_delete_policy_order_guard` covers removal; `test_order_guard_exempts_admin` covers the `unless` clause.
  - `test_put_policy_stale_lookup_returns_conflict`, `test_put_policy_batch_stale_lookup_returns_conflict`, and
    `test_delete_policy_stale_lookup_returns_conflict` cover the `409` mapping against the real conditional writes.
  - `test_put_policy_rejects_negative_order`, `test_put_policy_rejects_update_to_negative_order`,
    `test_put_policy_batch_rejects_negative_order`, and `test_default_policy_order_rejects_negative` cover the
    order floor.
- `crates/permission-db/src/tests.rs`:
  - `test_add_policy_rejects_mismatched_expected_order`, `test_add_policy_rejects_existing_policy_when_absence_expected`,
    `test_add_policy_inserts_when_expected_policy_was_deleted`, and `test_add_policy_rejects_system_policy_collision`.
  - `test_add_policy_batch_mismatched_expected_order_writes_nothing`,
    `test_add_policy_batch_rejects_existing_policy_when_absence_expected`,
    `test_add_policy_batch_updates_when_expected_order_matches`, and
    `test_add_policy_batch_rejects_system_policy_collision`.
  - `test_remove_policy_requires_expected_order`, `test_remove_policy_missing_id_succeeds`, and
    `test_remove_policy_rejects_system_policy`.
  - `test_get_policies_by_hashes_returns_only_known_policies`.
  - `test_set_system_policies_duplicates_keep_first_entry` shows that `database.init` entries with the same
    canonical text are stored once, with the first entry's order and comment.
  - `test_rewriting_legacy_policy_text_stores_the_computed_hash` shows that writing the text of a row without a
    hash again, single or batched, inserts a new row and that the hash lookup finds only the new row.
  - `test_policy_config_rejects_negative_order`, `test_policy_config_accepts_zero_and_omitted_order`, and
    `test_config_file_rejects_negative_order`.

## See also

- Service documentation: *Policy language → Restricting policy order* and *Managing policies through the REST
  API → Authentication and authorization*.
- [security/policy-normalization.md](policy-normalization.md) — canonical policy text and hashes.
- [security/system-policies.md](system-policies.md) — initial policies and the API-write guards that protect them.
- [Cedar — entities and context JSON syntax](https://docs.cedarpolicy.com/auth/entities-syntax.html)
- [PostgreSQL 17 — INSERT, ON CONFLICT](https://www.postgresql.org/docs/17/sql-insert.html#SQL-ON-CONFLICT)
- [PostgreSQL 17 — explicit locking and deadlocks](https://www.postgresql.org/docs/17/explicit-locking.html)

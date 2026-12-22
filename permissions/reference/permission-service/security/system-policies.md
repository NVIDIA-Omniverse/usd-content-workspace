# System policies — security assumptions

This document records the deliberate design decisions behind system policies, the initial policies the PostgreSQL
backend loads from `database.init.policies` on startup, so reviewers do not re-open settled questions. It covers two
attack surfaces:

- An API caller with a `permissions:edit` grant changing or deleting a policy that operators defined as an initial
  policy, for example an administrator grant or a `forbid` guard.
- Requests evaluated while a starting replica replaces the system policies, for example during a rolling update.

## Scope

- **Producer:** the startup loader `set_system_policies` in
  `crates/permission-service/src/service/authorization.rs` reads, remaps, and validates the policy file,
  passes the policies to storage, and exits the process when storage fails.
- **Storage:** `PostgresPolicyStorage::set_system_policies` in `crates/permission-db/src/postgres.rs`
  replaces the system rows in one transaction, using the shared batch upsert `upsert_policy_rows`.
- **Consumers:** every API write path in `crates/permission-db/src/postgres.rs`, which refuses to touch a row with
  `system = TRUE`: `add_policy`, `add_policy_batch` through `upsert_policy_batch`,
  `lock_and_verify_orders`, and `upsert_policy_rows`, and `remove_policy`. The HTTP
  handlers map the refusal to `403 Forbidden`. Every authorization request reads the committed policies.
- **Not covered:** the config-file backend, which is read-only and rejects every write.
- **Upstream dependencies:** PostgreSQL 17 `INSERT ... ON CONFLICT DO UPDATE`, Read Committed isolation, and
  table-level locks (`LOCK TABLE`).

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Source of truth | The policy file is authoritative for the set of system policies; startup replaces the stored set with it when `INIT_POLICIES_FILE` is set, and leaves it unchanged otherwise. The Helm chart always sets it in postgres mode, with `policies: []` for an empty `database.init.policies` | Operators control initial policies through the deployment, not through the API; removing the last initial policy from the Helm values removes it from the database. |
| API writes | Never update or delete a row with `system = TRUE`, independent of meta-permissions | An initial guard or administrator grant cannot be removed by any API caller. |
| Same text as an API policy | The stored row becomes a system policy, takes the file's `order` and `comment`, and `created_by` becomes `SYSTEM` | The seed wins; no row can look like a system policy while still being editable. |
| Operator visibility | One `warn` log with `policy_id` for each API policy turned into a system policy | The conversion changes what the API allows on that row, so operators can see it. |
| Replacement | Delete and re-insert in one Read Committed transaction | Other sessions see either the old or the new complete set, never an empty or partial one. |
| Concurrent seeders | Serialized by `LOCK TABLE policies IN EXCLUSIVE MODE` at the start of the seeding transaction | Replicas that start together replace the set one after another instead of rejecting each other; reads continue, and API policy writes wait until the seed commits. |
| Seeding failure | Logged at `error`; the process exits with status `1` | A replica never serves with a system set it could not load. |

## Trust boundaries

- **Trusted:** operators who write `database.init.policies` (Helm) or the policy file the service reads at startup,
  and every process that shares the database.
- **Untrusted:** API callers, including those with a partial `permissions:edit` grant. They control policy text,
  `order`, and `comment`, and may submit the text of an initial policy at any time, including during startup.
- **Deployment assumptions:**
  - Guards and administrator grants that must not be removable are defined as initial policies (see
    `security/policy-order-guard.md`).
- **Consequences when violated:** a guard stored only through the API is protected only by the meta-permissions in
  force.

## Threat model

The realistic actor is an authenticated caller with a `permissions:edit` grant who wants to remove or weaken an
initial policy, for example a `forbid` guard or an administrator `permit`, or to benefit from it being missing.

Goals:

- **No removal:** the caller cannot delete a system policy.
- **No overwrite:** the caller cannot change the `order` or `comment` of a system policy by re-submitting its text,
  alone or in a batch, including while a replica is seeding.
- **No pre-seeding:** the caller cannot keep an initial policy editable by creating a policy with the same text
  before an operator adds it to the policy file.
- **No gap:** no request is evaluated without the system policies because a replica is replacing them. A decision
  made in such a gap could otherwise stay in another replica's evaluation cache for the cache's lifetime.

Non-goals:

- Preserving an API policy's own history once the same text is seeded. The seed replaces its `order`, `comment`,
  `created_by`, and `created_at`.
- Invalidating other replicas' caches when the policy file changes. Seeding publishes no policy-change event.

## Design and rationale

**Decision: API writes refuse system rows in the statement that writes.** Each guard is part of the write itself,
so a concurrent change cannot slip a system row past a separate check:

- Single `PUT`: `ON CONFLICT DO UPDATE ... WHERE policies.system = FALSE` (`postgres.rs`). A skipped update
  is reported as `403` when the row is a system policy.
- Batch `PUT`: `lock_and_verify_orders` rejects locked system rows, and the upsert's `WHERE NOT EXISTS (... system =
  TRUE ...)` guard plus `WHERE policies.system = FALSE` reject the whole batch.
- Delete: `DELETE ... WHERE id = $1 AND system = FALSE AND "order" = $2`.

**Decision: seeding turns an API policy with the same text into a system policy.** Policies are deduplicated by the
hash of their canonical text, so a seed policy and an API policy with the same text share one row. The shared
upsert's `ON CONFLICT DO UPDATE` sets `system = EXCLUDED.system`. The API paths always write
`system = FALSE` and never update a system row, so the assignment changes nothing for them. Before this decision,
the conflicting row took `created_by = SYSTEM` but kept `system = FALSE`, so it looked like a system policy while
any caller allowed to edit its order could delete or overwrite it. The rejected alternative, refusing to start
when the file collides with an API policy, would make a routine operator action (promoting an API policy into the
seed) break the deployment.

**Decision: log each conversion.** `warn_absorbed_policies` logs one `warn` message with `policy_id`
for each converted row. A converted row is one the upsert reports as updated rather than inserted, because all
previous system rows were deleted first in the same transaction. Duplicate entries in the file map to the same row
and are logged once.

**Decision: replace the system set in one transaction.** `set_system_policies` locks the table, deletes the
system rows, runs the shared upsert, and commits, all in one transaction. Until the commit, other
sessions read the previous committed set
([Read Committed](https://www.postgresql.org/docs/17/transaction-iso.html#XACT-READ-COMMITTED)). Before this
decision the delete committed on its own and the insert ran later in a separate transaction, so other replicas
evaluated requests without the system policies in between, for example without a `forbid` guard. A dropped or
failed transaction rolls back
([tokio-postgres `Transaction`](https://docs.rs/tokio-postgres/0.7.18/tokio_postgres/struct.Transaction.html)), so
the previous set stays in place.

**Decision: serialize seeders with a table lock.** The seeding transaction starts with
`LOCK TABLE policies IN EXCLUSIVE MODE`. The lock waits for conflicting locks and is held until the
transaction ends, on commit or rollback ([`LOCK`](https://www.postgresql.org/docs/17/sql-lock.html)). Without it,
two replicas starting together interleaved: the second one's upsert saw the first one's committed system rows, or
waited on its uncommitted rows and then skipped them, so the second replica's whole batch was rejected as
colliding with a system policy and its startup failed. `EXCLUSIVE` allows only concurrent `ACCESS SHARE` locks
([table-level locks](https://www.postgresql.org/docs/17/explicit-locking.html#LOCKING-TABLES)), so authorization
reads continue while API policy writes wait. It is chosen over `SHARE ROW EXCLUSIVE` because an API batch first
locks its rows with `SELECT ... FOR UPDATE` in `lock_and_verify_orders`, which takes `ROW SHARE` and
does not conflict with `SHARE ROW EXCLUSIVE`: a batch could lock seeded rows after the seeder took the table lock,
and the two would then deadlock on the batch's insert. A batch that already holds its locks when a seeder
arrives is queued ahead of the seeder's request, because PostgreSQL places a process that already holds a lock
conflicting with a waiter ahead of that waiter
([lock manager README](https://github.com/postgres/postgres/blob/REL_17_STABLE/src/backend/storage/lmgr/README),
rules 1 and 2), so that order cannot deadlock either. The rejected alternative, a transaction-level advisory lock
on a fixed key, needs a key reserved in the shared database and does not order seeding against API writes.

**Decision: pin Read Committed for seeding.** The transaction is started with an explicit
`ISOLATION LEVEL READ COMMITTED`, so seeding does not depend on the server's
`default_transaction_isolation`. Each statement takes its snapshot when it starts, after the lock wait, so the delete
removes the rows the previous seeder committed, and the upsert's system-collision guard sees this transaction's own
delete ([Read Committed](https://www.postgresql.org/docs/17/transaction-iso.html#XACT-READ-COMMITTED)). The guard
therefore needs no exception for the rows being replaced. Because `LOCK TABLE` is the first statement, a Repeatable
Read transaction would also take its snapshot after the lock wait
([`LOCK`](https://www.postgresql.org/docs/17/sql-lock.html)), so the pin is a safeguard rather than a requirement.

**Decision: fail startup when seeding fails.** The startup loader logs `Failed to assign system policies` at `error`
with the storage error and exits with status `1` (`authorization.rs`), like the other startup failures.

## Accepted trade-offs

- **An absorbed API policy follows the seed's lifecycle.** Once converted, the policy cannot be changed through the
  API and is deleted on the first startup whose policy file no longer contains it. Status: accepted; the seed is
  authoritative. Operators who want to keep it after removing it from the file must re-create it through the API.
- **API writes wait during seeding.** The table lock makes every API policy write wait until the seeding transaction
  commits, one delete and one batch upsert at startup. A write on a seeded text then gets `403`. Status: accepted;
  seeding is short and runs only at startup, and authorization reads do not wait.
- **`update_policy` has no system guard.** The storage method's `ON CONFLICT (id) DO UPDATE` does not check
  `system` (`postgres.rs`). No API path calls it; only storage wrappers and tests do. Status: open; re-raise
  only if an API path starts calling it.

Re-raise a finding here only if an API write can change or delete a row with `system = TRUE`, if a row with
`created_by = SYSTEM` loaded from the policy file can be changed or deleted through the API, or if a session can
read a state where the system set is missing or partial.

## Tests that lock this in

- `crates/permission-db/src/tests.rs`:
  - `test_set_system_policies_absorbs_identical_user_policy` covers the conversion: same id, the file's order,
    `created_by = SYSTEM`, `403`-mapped rejections of delete, single `PUT`, and batch `PUT`, and removal when the
    seed drops the policy.
  - `test_set_system_policies_concurrently_keeps_seed_visible` runs four seeders at a time for ten rounds on tables
    shared by all pooled connections, while a reader counts the stored policies. Every seeder must succeed, every
    count must equal the seed size, and every stored policy must be a system policy.
  - `test_add_policy_rejects_system_policy_collision`, `test_add_policy_batch_rejects_system_policy_collision`, and
    `test_remove_policy_rejects_system_policy` cover the API-write guards.
  - `test_set_system_policies` and `test_set_system_policies_empty` cover the replacement of the system set.

## See also

- Service documentation: *Database configuration → System policies*.
- [security/policy-order-guard.md](policy-order-guard.md) — the `permissions:edit` order guard that system
  policies are exempt from.
- [PostgreSQL 17 — INSERT, ON CONFLICT](https://www.postgresql.org/docs/17/sql-insert.html#SQL-ON-CONFLICT)
- [PostgreSQL 17 — transaction isolation](https://www.postgresql.org/docs/17/transaction-iso.html)
- [PostgreSQL 17 — LOCK](https://www.postgresql.org/docs/17/sql-lock.html)

# Metadata names — security assumptions

This document records the deliberate design decisions behind the names accepted by the metadata API
(`/v1beta/services/...`) and the system metadata file, so reviewers do not re-open settled questions. It covers
three attack surfaces: names that reach the metadata tables, replace-all requests that could leave a service
without its actions or resource types, and the startup step that widens the metadata columns.

## Scope

- **Producer:** the metadata write handlers in `crates/permission-service/src/http/metadata.rs`
  (`put_service_metadata`, `replace_service_actions`, `put_service_action`,
  `replace_service_resource_types`, `put_resource_metadata`); the validation rules on `ServiceMeta`
  and `ResourceTypeMeta` in `crates/permission-db/src/lib.rs` and on `Action` in
  `crates/permission-core/src/lib.rs`; `PostgresMetadataStorage` in
  `crates/permission-db/src/postgres.rs` (table definitions, column widening,
  `validate_seed_lengths`, `delete_service_meta`, `replace_service_actions`).
- **Consumers:** callers holding the `permissions:meta` meta-permission, such as administration UIs and
  deployment automation, and operators who seed system metadata through `database.init.metadata_file`.
- **Upstream dependencies:** the `metadata_services`, `metadata_actions`, and `metadata_resource_types`
  PostgreSQL tables; request validation with `garde` 0.22.

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Service names | At most 255 characters matching `^[a-zA-Z0-9_./-]+$`, otherwise `422` | Same rule as `Action.service` in authorization requests, so every service that can be registered can also be checked. |
| Action names | At most 255 characters matching `^[a-zA-Z0-9_.:/-]+$`, otherwise `422` | Same rule as `Action.name`. |
| Resource type and `parent_type` names | At most 255 characters matching `^[A-Za-z_][A-Za-z0-9_]*(::[A-Za-z_][A-Za-z0-9_]*)*$` with no Cedar reserved word in any `::` component, otherwise `422` | Same rule as `Resource.kind` (`security/entity-names.md`), so every registered type can be used in a request and in a policy. |
| `id_claim` | At most 255 Unicode scalar values (`garde` `chars` mode), otherwise `422` | Claim names are not restricted to a character set; the limit matches the column. |
| Column widths | `VARCHAR(255)` for every name column and `id_claim` | Every value that passes validation fits, so a valid request never fails with a database error. |
| Validation point | In the write handler, before the authorization check and before any storage call; deletes, including a replace-all with an empty list, accept any name | Invalid input is rejected without touching the database, and entries stored with names that earlier releases or seeds allowed can still be removed. |
| Replace-all lists | A name listed twice is rejected with `422`; delete and insert run in one transaction that first locks the table in `SHARE ROW EXCLUSIVE` mode | A failing request leaves the previous list in place, and concurrent writers run one after another, so the stored list is always one that a caller sent. |
| Service deletion | Resource types, actions, and the service record are removed in one transaction that first locks the three tables in `SHARE ROW EXCLUSIVE` mode | A failure leaves the service fully registered instead of partly removed, and a concurrent replace cannot add entries after the delete. |
| System metadata file (Postgres seed and config-file mode) | Every service, `idClaim`, action, resource type, and `parentType` is checked against the metadata API's rules before it is loaded; a name the API would reject stops startup with a message naming the service and the entry. In Postgres mode, `validate_seed_lengths` also stops startup when a service that leaves `idClaim` empty would store an `openId.principalIdClaim` longer than its column, and guards storage callers that skip `MetadataConfig::validate` | A name that no authorization request can refer to is caught when the deployment starts, and a seed that cannot be stored is reported clearly instead of as a database error. |
| Startup column widening | `ALTER TABLE ... ALTER COLUMN ... TYPE VARCHAR(255)` on every start, without a catalog check or lock timeout | The same lock as the existing `ADD COLUMN IF NOT EXISTS` startup statements on these tables; it is held briefly but waits for running queries. |

## Trust boundaries

- **Untrusted:** every path parameter and JSON body of the metadata write endpoints. Validation does not depend
  on who the caller is.
- **Trusted:** the system metadata file, which operators control. It is checked with the same rules as the API,
  not because its content is hostile, but so that a mistyped name fails the deployment instead of registering a
  service, action, or resource type that no request can use.
- **Deployment assumption:** `permissions:meta` is granted only to administrators and deployment automation. A
  holder can register, replace, or remove any non-system metadata; validation limits the shape of the input,
  not who may change it.

## Threat model

The realistic attacker is an authenticated caller with `permissions:meta`, or a client with a bug, that sends
names the storage cannot hold, duplicate entries, or very long values.

Goals:

- An invalid name is rejected with `422` and changes nothing.
- A replace-all request either applies completely or leaves the previous list in place.
- A registered name can always be used in an authorization request.

Non-goals:

- Limiting how many actions or resource types a caller may register.
- Restricting `permissions:meta` holders to their own services.

## Design and rationale

**Decision: reuse the authorization-request rules.** Metadata names are matched against the actions and resource
types of authorization requests, which accept only the `Action` and `Resource` rules in
`crates/permission-core/src/lib.rs`. `ServiceMeta` and `ResourceTypeMeta` use the same
patterns, and `type` and `parent_type` run the same reserved-word check, `validate_entity_type_name`.
Accepting other names in metadata would register names that no request can refer to.

**Decision: apply the API's name rules to the startup metadata.** `MetadataConfig::validate` in
`crates/permission-db/src/lib.rs` builds the same `ServiceMeta`, `Action`, and `ResourceTypeMeta` values the API
validates from every entry (`validate_names`) and then runs the existing one-owner-per-resource-type check
(`validate_unique_resource_types`). The service calls it on the seed file before Postgres seeding
(`set_system_metadata` in `crates/permission-service/src/service/authorization.rs`, which stops startup with
`Invalid system metadata`), and the config-file backend calls it when it loads its metadata file and when it adds
the intrinsic `permissions` service (`ConfigFileMetadataStorage::parse` and `set_system_metadata` in
`crates/permission-db/src/config_file.rs`); a failed load stops startup. Before, the seed file was checked for
lengths only and the config-file metadata for duplicate resource types only, so a name such as the service
`a:b` or the type `my-type`, which the API rejects with `422`, was loaded and could never be named by a request.
Helm renders the same file, so chart deployments are covered too.

**Decision: validate before authorization.** The handlers validate the payload first, as the policy handlers
do (`crates/permission-service/src/http/policies.rs`). The rules are static, so a `422` reveals
nothing about stored data or the caller's permissions.

**Decision: reject duplicate names instead of removing them.** A duplicate in a replace-all list is a client
error. Removing duplicates silently would hide the mistake and make the stored list differ from the request.

**Decision: one transaction per replace or delete.** `replace_service_actions` and `delete_service_meta` run all
their statements on one transaction and commit at the end (`postgres.rs`), so a
failure rolls back every step.

**Decision: lock the table before a replace or delete.** Under Read Committed, a `DELETE` only finds rows
committed before it started
([Transaction Isolation](https://www.postgresql.org/docs/17/transaction-iso.html#XACT-READ-COMMITTED)), so two
concurrent replaces of one service could each miss the other's new rows and then fail on the primary key
(`500`) or the unique type index (`409`), or leave a merged list that neither caller sent. A delete of the service
raced with a replace in the same way. `replace_service_actions`, `replace_resource_types`, and
`delete_service_meta` therefore start with `LOCK TABLE ... IN SHARE ROW EXCLUSIVE MODE` on the tables they change,
the mode that the [`LOCK` documentation](https://www.postgresql.org/docs/17/sql-lock.html) recommends when a
transaction changes data it has read, because it lets only one such transaction run at a time. Plain reads
(`ACCESS SHARE`) do not conflict with it
([Explicit Locking](https://www.postgresql.org/docs/17/explicit-locking.html)), so authorization lookups do not
wait. Other writers of the table, including single-record writes for other services, wait until the replace
commits, which is acceptable for these small administrative tables. Locking the parent `metadata_services` row
instead would not work, because actions and resource types can be registered without a service record.
`delete_service_meta` locks the three tables in the order in which `set_system_metadata` writes them, so the two
cannot deadlock.

**Decision: widen existing columns with a plain `ALTER TABLE` on every start.** Older releases created the
name columns as `VARCHAR(100)` and `id_claim` as `VARCHAR(20)`. At startup, the service runs
`ALTER TABLE ... ALTER COLUMN ... TYPE VARCHAR(255)` for the name columns of each metadata table
(`postgres.rs`), in the same way as the existing `ADD COLUMN IF NOT EXISTS` statements.
`ALTER TABLE ... TYPE` takes an `ACCESS EXCLUSIVE` lock
([Explicit Locking](https://www.postgresql.org/docs/17/explicit-locking.html)), but widening `varchar` does not
rewrite the table because the old type is binary coercible to the new one
([ALTER TABLE](https://www.postgresql.org/docs/17/sql-altertable.html#SQL-ALTERTABLE-NOTES)), and the metadata
tables hold only a few rows per service, so the lock is held only briefly once granted. It is taken on every
start, even when the columns are already wide, and like any lock request it waits for conflicting locks without
a timeout, so a long-running query or open transaction on a metadata table delays startup, and later metadata
reads queue behind the waiting statement. The `ADD COLUMN IF NOT EXISTS` statements that startup already runs on
these tables take the same lock (`AT_AddColumn` and `AT_AlterColumnType` both map to `AccessExclusiveLock` in
[`tablecmds.c`](https://github.com/postgres/postgres/blob/REL_17_STABLE/src/backend/commands/tablecmds.c)),
so the widening adds no new wait condition. The statements are therefore not made conditional and set no lock
timeout.

## Accepted trade-offs

- **Old replicas fail uncached metadata lookups during the first rolling upgrade.** Releases up to 0.0.54 cache
  prepared statements per connection and keep them across pool recycling. Widening a column changes its type
  modifier, and PostgreSQL rejects a cached statement whose result type changed with
  `cached plan must not change result type` (SQLSTATE `0A000`). Old replicas therefore return `500` or
  `INTERNAL` for requests whose metadata is not in their metadata cache, from the first new replica's start until
  they are replaced. Avoiding it would need a release that clears the statement cache on this error before a
  later release widens the columns; for a one-time error window that the metadata cache limits, the upgrade
  notes recommend a low-traffic window instead. Status: accepted.
- **Startup metadata with names the API rejects no longer starts.** A deployment whose seed or config-file
  metadata contains such a name, which earlier releases loaded, fails to start after the upgrade with a message
  naming the service and the entry. The whole deployment stops starting, including the valid services in the same
  file, until the operator fixes or removes the entry; the CHANGELOG asks operators to do that before upgrading. A service, action, or resource type
  name the API rejects could not be used by any request. A `parentType` the API rejects can sit on a valid type
  that requests use: its folder ancestors are built only for URL-shaped ids, so requests for other ids worked, and
  such a deployment now stops starting too. Status: accepted.
- **`409` became `422` for duplicate resource types.** A replace-all list that named the same resource type
  twice used to fail inside the database, returning a misleading conflict. It now fails validation first. No
  such request ever succeeded. Status: accepted.

## Tests that lock this in

- `test_validate_names_accepts_names_the_api_accepts`, `test_validate_names_rejects_names_the_api_rejects`,
  `test_validate_rejects_resource_type_registered_by_two_services`,
  `test_config_file_metadata_storage_rejects_invalid_names`,
  `test_config_file_set_system_metadata_rejects_invalid_names`,
  `test_replace_service_actions_failure_keeps_previous_actions`,
  `test_set_system_metadata_accepts_names_at_column_limit`,
  `test_set_system_metadata_rejects_names_longer_than_columns`,
  `test_initialize_widens_metadata_columns_created_by_older_releases`,
  `test_replace_service_actions_waits_for_concurrent_writer`,
  `test_replace_resource_types_waits_for_concurrent_writer`,
  `test_delete_service_meta_waits_for_concurrent_writer`, and
  `test_delete_service_meta_failure_keeps_all_metadata` in `crates/permission-db/src/tests.rs`.
- `test_startup_rejects_seeded_metadata_name_the_api_rejects` in `crates/permission-service/src/tests.rs`.
- `test_replace_service_actions_rejects_duplicate_names`,
  `test_replace_service_resource_types_rejects_duplicate_types`, `test_put_service_metadata_validates_names`,
  `test_action_writes_validate_names`, `test_resource_type_writes_validate_names`, and
  `test_metadata_writes_reject_names_that_authorization_requests_reject` in
  `crates/permission-service/src/tests.rs`.

## See also

- `crates/permission-service/src/http/metadata.rs`, `crates/permission-db/src/postgres.rs`,
  `crates/permission-db/src/lib.rs`
- [security/principal-id-resolution.md](principal-id-resolution.md) — how a service's `idClaim` is used.
- [PostgreSQL 17 — ALTER TABLE](https://www.postgresql.org/docs/17/sql-altertable.html)
- [PostgreSQL 17 — Explicit Locking](https://www.postgresql.org/docs/17/explicit-locking.html)
- [garde 0.22.1](https://docs.rs/garde/0.22.1/garde/)

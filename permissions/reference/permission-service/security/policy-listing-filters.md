# Policy listing filters — security assumptions

This document records the deliberate design decisions behind the caller-supplied filters of the policy listing
endpoint (`GET /v1beta/policies/`), so reviewers do not re-open settled questions. It covers two attack surfaces:
filter values that reach the PostgreSQL query, and filters that a caller with read access could use to make the
listing expensive for the database. It currently records the `created_by` filter and the `<service>:*` action
wildcard.

## Scope

- **Producer:** `get_policies_paginated_api` and `PolicyPageQuery` in
  `crates/permission-service/src/http/policies.rs` (view gate, action parsing, `created_by` mapping, validation); `get_policies_paginated` in `crates/permission-db/src/postgres.rs` (action
  wildcard condition, `escape_like_literal`, `created_by` condition) and
  `crates/permission-db/src/config_file.rs` (action wildcard and `created_by` matches).
- **Consumers:** callers of the policy management REST API, such as administration UIs and automation.
- **Upstream dependencies:** the `policies` table and its `policies_created_by_order_id_idx` index
  (`crates/permission-db/src/postgres.rs`), and request validation with `garde` 0.22.

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Access to the listing | `permissions:view` meta-permission, checked without a resource or principal (`policies.rs`) | A caller who may list policies may already list all of them, including every `created_by` value. |
| Information returned | Unchanged; `created_by` was already a response field | The filter narrows a result set the caller can already page through, so it reveals nothing new. |
| How the value reaches SQL | Bound statement parameter (`postgres.rs`) | The value is never interpolated into SQL text, so it cannot change the query. |
| Length limit | At most 255 Unicode scalar values (`garde` `chars` mode), otherwise `422` | Matches the `VARCHAR(255)` column, so a longer value can never match and is rejected early. |
| `NULL` sentinel | Mapped to the empty string | Same convention as the `principal`, `group`, `action`, and `resource` filters. |
| Query cost | Served by the `(created_by, "order", id)` index | A filtered page reads only the matching index entries in page order instead of scanning and sorting the table. |
| Action wildcard | `action=<service>:*` sent as the bound `LIKE` pattern `<escaped service>:%` (`postgres.rs`) | `%`, `_`, and `\` in the service are escaped, so the service matches literally, as in the config-file backend. |

## Trust boundaries

- **Untrusted:** every query parameter of `GET /v1beta/policies/`, including `created_by` and the service of an
  `action` wildcard. The listing does not apply the `Action` pattern of the write payloads to the `action`
  filter, so the service may contain any character except `:`.
- **Trusted:** the stored `created_by` values, which the service writes from the authenticated caller's
  principal id (`policies.rs`) or sets to `SYSTEM` for system policies.
- **Deployment assumption:** `permissions:view` is granted only to callers who may see the whole policy set.
  If it is granted broadly, those callers can read every policy whether or not the filter exists.

## Threat model

The realistic attacker is an authenticated caller with `permissions:view`. They may try to inject SQL through
a filter value, or send many filtered listings to load the database. A second risk needs no attacker: a client
that lists `<service>:*` and then acts on the result, such as a cleanup job that deletes what it lists, must
not receive policies of another service.

Goals:

- A filter value cannot change the structure of the SQL statement.
- A filter value cannot widen the match beyond its documented meaning.
- A listing filtered by `created_by` does not cost more than a bounded index range scan for the requested page.
  The action wildcard is excluded: it reads every candidate row (see "Accepted trade-offs").
- The filter exposes no policy or field the caller could not already list.

Non-goals:

- Hiding the creators of policies from callers who hold `permissions:view`.
- Bounding the cost of deep `OFFSET` pages, which grows with the offset for every filter.
- Making the action wildcard use an index. `policies_action_idx` (`postgres.rs`) is a default-operator-class
  B-tree, which cannot serve a `LIKE` prefix under a non-C collation, with or without escaping.

## Design and rationale

**Decision: exact match only.** `created_by` is compared with `=`. There is no prefix or pattern matching, so
the value needs no escaping and the index can serve every filtered query.

**Decision: index `(created_by, "order", id)`.** The listing orders by `"order" ASC, id ASC` (`postgres.rs`). With `created_by` fixed by equality, the index returns rows already in that order, so the database can
stop after `offset + limit` entries. A single-column index would not do this: for a creator who owns most of
the rows, the database would still have to sort all of that creator's rows.

**Decision: build the index at startup like the existing indexes.** The service runs
`CREATE INDEX IF NOT EXISTS` on startup. PostgreSQL lets other sessions read the table during a regular index
build but makes inserts, updates, and deletes wait until it finishes
([CREATE INDEX](https://www.postgresql.org/docs/17/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY)). The
authorization queries only read the table, so they keep working during the build.

**Decision: the action wildcard matches the service literally.** `action=<service>:*` selects the actions of
exactly `<service>`. The Postgres backend expresses it as `action LIKE $n` with the bound pattern
`<service>:%`. In `LIKE`, `_` matches any single character and `%` any sequence, so without escaping
`my_svc:*` also listed `myXsvc:get`, and `%:*` listed every action-scoped policy. `escape_like_literal`
(`postgres.rs`) prefixes `\`, `%`, and `_` with `\`, which is the default `LIKE` escape character
([PostgreSQL 17 — LIKE](https://www.postgresql.org/docs/17/functions-matching.html#FUNCTIONS-LIKE)), so only the
trailing `%` is a pattern character. The config-file backend compares the service with `==` (`config_file.rs`), and both backends split the action at the first `:`, so both return the same policies.

**Decision: escape in the bound value, not with an `ESCAPE` clause.** The SQL text stays exactly as before,
so the prepared statement and its plans are unchanged. An explicit `ESCAPE '\'` was rejected: PostgreSQL turns
it into a `like_escape($n, '\')` call. Once the cached statement switches to a generic plan, that call runs for
every row the filter reads, which made full scans over 1.2 million rows about 9–14% slower. Custom plans were
identical either way.

## Accepted trade-offs

- **Policy writes pause during the first startup after the upgrade.** Building the index on a large `policies`
  table makes policy writes wait until the build completes. Reads, including authorization, are not blocked.
  A concurrent build was considered and rejected: a failed concurrent build leaves an invalid index that
  `IF NOT EXISTS` then skips. Status: accepted.
- **`created_by` records the latest writer.** Re-submitting the same policy text replaces `created_by` with
  the latest caller, so the filter matches the caller who last wrote the policy. The field is an audit aid, not
  an authorization input. Status: accepted.
- **The action wildcard reads every candidate row.** With no other selective filter, a wildcard listing for a
  rare or missing service walks `policies_order_id_idx` and filters each row, so it is not bounded by an index
  range scan like a `created_by` listing. The cost is the same as before the escaping, and the caller could
  already page through the whole table. Status: accepted.

## Tests that lock this in

- `test_get_policies_paginated_filtered_by_created_by` and
  `test_config_file_get_policies_paginated_filtered_by_created_by` in `crates/permission-db/src/tests.rs`.
- `test_get_policies_filtered_by_created_by`, `test_get_policies_filtered_by_null_created_by`, and
  `test_get_policies_rejects_created_by_above_max_length` in `crates/permission-service/src/tests.rs`.
- `test_escape_like_literal`, `test_get_policies_paginated_with_wildcard_action_matches_service_literally`, and
  `test_config_file_wildcard_action_matches_service_literally` in `crates/permission-db/src/tests.rs`.

## See also

- `crates/permission-service/src/http/policies.rs`, `crates/permission-db/src/postgres.rs`,
  `crates/permission-db/src/config_file.rs`
- [security/policy-order-guard.md](policy-order-guard.md) — the `permissions:edit` checks on policy writes.
- [PostgreSQL 17 — CREATE INDEX](https://www.postgresql.org/docs/17/sql-createindex.html)
- [PostgreSQL 17 — Indexes and ORDER BY](https://www.postgresql.org/docs/17/indexes-ordering.html)
- [PostgreSQL 17 — LIKE](https://www.postgresql.org/docs/17/functions-matching.html#FUNCTIONS-LIKE)
- [PostgreSQL 17 — Operator classes](https://www.postgresql.org/docs/17/indexes-opclass.html)
- [garde 0.22.1 — length rule modes](https://docs.rs/garde/0.22.1/garde/)

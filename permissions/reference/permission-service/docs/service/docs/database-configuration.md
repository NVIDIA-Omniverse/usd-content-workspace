(permission-service-database-configuration-database-configuration)=
# Database Configuration

The Permission Service supports two storage backends: **PostgreSQL** (default) and **Config File** (read-only YAML
files).

(permission-service-database-configuration-selecting-the-database-type)=
## Selecting the Database Type

Set the `DATABASE_TYPE` environment variable or `--database-type` CLI argument:

| Value         | Description                                                               |
|---------------|---------------------------------------------------------------------------|
| `postgres`    | Uses PostgreSQL as the read-write storage backend (default).              |
| `config-file` | Uses YAML files as a read-only storage backend; writes are not supported. |

(permission-service-database-configuration-helm-chart)=
### Helm Chart

All storage-related settings are under the `database` section in Helm values:

```yaml
database:
  type: "config-file"       # or "postgres"

  # Initialization data for policies and metadata.
  # The chart creates a ConfigMap and mounts these as files inside the container.
  # In config-file mode, these files are used as the storage backend.
  # In postgres mode, policies are loaded as system policies on startup.
  init:
    policies:
      - policy: "permit(principal, action, resource);"
    services:
      - name: "my-service"

  # Postgres settings (ignored when type is "config-file")
  postgres:
    host: "postgres-host"
    port: 5432
    user: "postgres"
    # ... other postgres settings
```

When `database.init.policies` or `database.init.services` are provided, the chart creates a ConfigMap and mounts it at
`/etc/permission-config/`. The `INIT_POLICIES_FILE` and `INIT_METADATA_FILE` env vars are set to the mounted file paths.

In **config-file** mode, these files are used as the read-only storage backend. The `database.postgres` settings are
ignored.

In **postgres** mode, policies from `database.init.policies` are loaded as system policies on startup. Entries with
the same canonical text are stored once, with the `order` and `comment` of the first entry, as in a batch write.

(permission-service-database-configuration-system-policies)=
### System Policies

In **postgres** mode, the policy file is authoritative for the set of system policies. On every startup with a policy
file configured, the service replaces the stored system policies with the policies in the file: system policies that are no longer in the file are
deleted, and the remaining ones take the `order` and `comment` from the file. System policies are re-created on each
startup, so their ids can change between startups. System policies have `created_by` set to
`SYSTEM`, and the policy management API refuses to change or delete them with `403 Forbidden`, whatever the caller's
meta-permissions.

In postgres mode, the Helm chart always configures a policy file (`INIT_POLICIES_FILE`). When
`database.init.policies` is empty, the file contains `policies: []`, so removing the last entry and upgrading the
release deletes the remaining system policies. Outside Helm, the replacement runs only when `INIT_POLICIES_FILE` is
set and not empty; without it, startup leaves the stored system policies unchanged, so removing the setting does not
delete the system policies that earlier startups stored. To remove all of them, point `INIT_POLICIES_FILE` at a file
that contains `policies: []` and restart the service.

A policy created through the API can have the same canonical text as a policy in the file, for example when an
administrator later adds that policy to `database.init.policies`. On startup, the service turns that stored policy
into a system policy instead of keeping two copies:

- The policy takes the `order` and `comment` from the file and `created_by` becomes `SYSTEM`.
- From then on, it cannot be changed or deleted through the API.
- It is deleted on the first startup whose policy file no longer contains it, like any other system policy.
- The service logs a `warn` message with the policy's `policy_id` for each converted policy.

The replacement runs in a single database transaction. Until it commits, other replicas and requests keep seeing
the previous complete set of system policies, so a rolling update never serves requests without them. Replicas
that start at the same time against the same database take turns: each one waits for the previous replacement to
commit, then applies its own. If the replacement fails, the service logs `Failed to assign system policies` at
`error` level and exits with status `1`, and nothing is changed in the database.

Replicas take turns through a table lock: the replacement starts with `LOCK TABLE policies IN EXCLUSIVE MODE`
([`LOCK`](https://www.postgresql.org/docs/17/sql-lock.html)). Authorization requests keep reading policies while a
replica seeds, and policy writes through the API wait until the replacement commits.

(permission-service-database-configuration-schema-initialization)=
### Schema Initialization

In **postgres** mode, the service creates its tables and indexes on startup when they do not exist yet. After an
upgrade that adds an index, the first startup builds it over the existing rows. While PostgreSQL builds an index,
other sessions can still read the table, but inserts, updates, and deletes wait until the build finishes. On a
large `policies` table, authorization requests and policy listings continue to be served during the build, while
policy writes are delayed until it completes. Later startups find the index in place and skip the build.

Releases before 0.0.55 created the metadata name columns with a limit of 100 characters and the `idClaim` column
with a limit of 20 characters. On every start, the service widens these columns to 255 characters with
`ALTER TABLE ... ALTER COLUMN ... TYPE VARCHAR(255)`. The change does not rewrite the metadata tables. Like the
`ADD COLUMN IF NOT EXISTS` statements that startup already runs on these tables, it takes an exclusive lock on each
metadata table on every start, even when the columns are already wide. While a long-running query or an open
transaction uses a metadata table, startup waits for it, and metadata reads from other replicas queue behind the
waiting statement. The `policies` table is not changed.

Replicas that still run 0.0.54 or earlier during a rolling upgrade keep prepared metadata statements whose result
columns have the old widths. Once the first replica of this release has widened the columns, PostgreSQL rejects
those statements with `cached plan must not change result type`, so the old replicas answer requests whose metadata
is not in their metadata cache with `500 Internal Server Error` (`INTERNAL` on gRPC) until they are replaced. This
happens only during the first upgrade; upgrade in a low-traffic window.

(permission-service-database-configuration-policies-stored-before-version-0-0-51)=
### Policies Stored Before Version 0.0.51

Version 0.0.51 added the `policy_hash` column, which holds the MD5 digest of a policy's canonical Cedar text and
lets a write that submits the same text update the stored record instead of inserting a new one. Upgrading does not
fill the column for existing records, and the service does not migrate them. When it reads such a record, the
service computes the digest from the stored text the same way a write would, so the record is listed, fetched, and
evaluated like any other. If the stored text is not valid Cedar, the service logs a warning that names the policy
id on every read of the record instead of failing the read. Authorization requests that select such a policy fail
with `400 Bad Request` on REST and `INVALID_ARGUMENT` on gRPC, because its text cannot be evaluated; for a policy
without scopes, that is every authorization request. The fault is in the stored record, not in the request: use the
warning to find the policy id, and replace or delete the record.

The unique index on `policy_hash` treats null values as distinct, so a write never matches a record without a
digest: submitting its text again inserts a second record. To find the affected records, run this query. It uses
the existing index on `policy_hash`, so it does not scan the whole table:

```sql
SELECT id, "order", system FROM policies WHERE policy_hash IS NULL;
```

To make one of them updatable through the API, submit its text again with the same `order`, then delete the old
record by its id, as described under {ref}`Managing policies through the REST API <permission-service-policy-management-managing-policies-through-the-rest-api>`.
Records with `system` set to `true` are system policies, which the API refuses to change or delete. They are
replaced on the next startup with a configured policy file (see {ref}`System Policies <permission-service-database-configuration-system-policies>`);
a policy file that contains `policies: []` removes them.

(permission-service-database-configuration-policy-records-edited-outside-the-api)=
### Policy Records Edited Outside the API

A record whose `policy` column is `NULL` cannot be written through the API; it can only come from editing the table
with SQL. Every read that returns such a record fails:

- Authorization requests that select it fail with `500 Internal Server Error` on REST and `INTERNAL` on gRPC, and
  the error message names the policy id.
- `GET /v1beta/policies/` listings that include it, and `GET` and `DELETE /v1beta/policies/{id}` for it, fail with
  `500 Internal Server Error`; the service log names the policy id.
- If the record still has its `policy_hash`, submitting the same text again fails with `500 Internal Server Error`,
  and a startup whose `database.init.policies` contains that text stops with `Failed to assign system policies`.

Requests that do not read the record are not affected. Because the API cannot delete it, remove it with SQL. Finding
such records reads the whole table, because no index covers the condition:

```sql
SELECT id, "order", system FROM policies WHERE policy IS NULL;
DELETE FROM policies WHERE policy IS NULL;
```

(permission-service-database-configuration-environment-variables)=
### Environment Variables

| Variable             | Description                            |
|----------------------|----------------------------------------|
| `DATABASE_TYPE`      | `postgres` or `config-file`            |
| `INIT_POLICIES_FILE` | Path to the policy YAML file on disk   |
| `INIT_METADATA_FILE` | Path to the metadata YAML file on disk |

(permission-service-database-configuration-config-file-mode)=
## Config File Mode

In config file mode, the service reads policies and metadata from YAML files on disk. It reads both files once, at
startup, and refuses to start when either file is missing or invalid. A later change to a file applies only after the
service restarts. With Helm, `helm upgrade` with changed `database.init` values restarts the pods automatically; see
{ref}`Setting up default policies <permission-service-deployment-setting-up-default-policies>`.

Every request that would create, update, or delete a policy or service metadata record is rejected with
`501 Not Implemented` and a "not supported" message.

(permission-service-database-configuration-policy-file-format)=
### Policy File Format

```yaml
policies:
  - policy: "<cedar_policy_text>"
    order: 0
    comment: "<free-form note>"
```

Each entry under `policies` must include a `policy` field with Cedar policy text. Scope fields are inferred from Cedar
text for both database backends.

The optional `order` sets the evaluation order of the entry; lower values are evaluated first. It defaults to `0` and
must be `0` or greater. The service refuses to start when an entry has a negative `order`. The optional `comment` is
a free-form note that is never used during authorization.

The same inference behavior is used by REST write APIs (`PUT /v1beta/policies/` and
`PUT /v1beta/policies/batch/`): each payload item must contain exactly one Cedar statement. Client-provided
`principal`/`action`/`resource` fields are ignored when present.

(permission-service-database-configuration-scope-inference)=
### Scope Inference

Every policy stored in the service has five optional scopes: **principal**, **group**, **action**, **resource**, and
**resource prefix**.
When an authorization request arrives, the service fetches all policies whose scopes match the request — a policy is
fetched when its scope equals the corresponding request field, or when its scope is not set. A policy with an unset
scope is called a **global policy** for that scope: it is fetched regardless of the value provided in the
authorization request.

The **group** scope is matched against the requesting principal's group memberships rather than a single request
field: a group-scoped policy is fetched when the request principal belongs to that group (its id appears in the
configured groups claim — see {ref}`Groups and membership <permission-service-policy-language-groups-and-membership>`),
in addition to the usual unscoped policies.

The **resource prefix** scope is matched against the folder hierarchy of the requested resource: a prefix-scoped policy
is fetched when its folder is one of the folders that contain the request's resource id (see
{ref}`Resource hierarchies <permission-service-policy-language-resource-hierarchies>`).

After fetching, the Cedar policy text is evaluated against the full request to produce the final allow or deny decision.
Scopes control which policies are fetched; Cedar controls the outcome. For how fetched policies are grouped by `order` and combined under each resource type's evaluation priority, see {ref}`How authorization requests are evaluated <permission-service-policy-evaluation-how-authorization-requests-are-evaluated>`.

When a policy is loaded from the configuration file, the service reads the Cedar text and infers each scope
automatically:

- If the Cedar constraint is an exact equality, the scope is set to that value.
  For example, `principal == Principal::"alice"` sets the principal scope to `alice`, and
  `action == Action::"storage:read"` sets the action scope to `storage:read`.
- If the principal constraint is membership in a `Group` entity, the **group** scope is set to that group id. For
  example, `principal in Group::"platform-admins"` sets the group scope to `platform-admins` (and leaves the principal
  scope unset). This is the first-class, persisted form of `principal.groups.contains("platform-admins")`.
- If the resource constraint is a hierarchy membership, `resource in <Type>::"<url>/"`, the **resource prefix** scope
  is set to that folder (and the resource scope is left unset). For example,
  `resource in folder::"https://main/docs/"` sets the resource prefix scope to the `folder` subtree
  `https://main/docs/`. `resource is <T> in <Type>::"<url>/"` sets the same scope when the id after `in` is a URL.
- If the Cedar constraint cannot be reduced to a single exact value (for example `is`, `principal in` a non-`Group`
  type, lists with multiple values, or an unconstrained `principal`/`action`/`resource`), the scope is left unset and
  the policy becomes global for that scope.

A policy where all scopes are unset — such as `permit(principal, action, resource);` — is fully global. It is
fetched for every authorization request, and Cedar alone decides whether to allow or deny.

Each policy entry must contain exactly one Cedar policy statement. If an entry contains multiple statements, policy
loading fails.

(permission-service-database-configuration-limitations)=
### Limitations

- Scopes are used for policy retrieval only. Cedar policy text is always authoritative for the final authorization
  decision.
- Resource IDs inferred from Cedar follow the same normalization and encoding behavior used by policy validation.

(permission-service-database-configuration-policy-example)=
#### Policy Example

```yaml
policies:
  # Global permit — no constraints, applies to everything
  - policy: "permit(principal, action, resource);"

  # Scoped to a specific action
  - policy: 'permit(principal, action == Action::"my-service:read", resource);'

  # Scoped to action + principal + resource
  - policy: >-
      permit(
        principal == User::"user123",
        action == Action::"my-service:write",
        resource == Resource::"my-service:document/doc1"
      );

  # Cedar policy with a "when" condition
  - policy: >-
      permit(principal, action, resource)
      when { principal.sub == "admin" && resource.tag == "public" };

  # Cedar policy with an "unless" condition — no constraints (global)
  - policy: >-
      forbid(principal, action, resource)
      unless { principal.sub == "superadmin" };
```

(permission-service-database-configuration-metadata-file-format)=
### Metadata File Format

```yaml
services:
  - name: "<service_name>"
    principal:
      idClaim: "<claim>"                     # optional, JWT claim used as principal ID
    actions: # optional, list of action names
      - "<action_name>"
    resourceTypes: # optional, list of resource types
      - type: "<resource_type>"
        evaluationPriority: "<permit|forbid>"   # optional, defaults to "forbid"
```

Every service, `idClaim`, action, resource type, and `parentType` in the metadata file must follow the same rules
as the {ref}`metadata API <permission-service-metadata-records>`, in both Postgres and config-file mode. An entry that
breaks them, for example the service `a:b`, the resource type `my-type`, or the `parentType` `my-folder`, stops the
startup with an error naming the service and the entry. In Postgres mode, a service that leaves `idClaim` empty also
stops the startup when `openId.principalIdClaim` is longer than 255 characters.

(permission-service-database-configuration-metadata-example)=
#### Metadata Example

```yaml
services:
  - name: "my-service"
    principal:
      idClaim: "sub"
    actions:
      - "read"
      - "write"
    resourceTypes:
      - type: "document"
        evaluationPriority: "forbid"
```

(permission-service-database-configuration-references)=
## References

- [PostgreSQL 17: CREATE INDEX — Building Indexes Concurrently](https://www.postgresql.org/docs/17/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY) — locking behavior of a regular index build.
- [PostgreSQL 17: Read Committed Isolation Level](https://www.postgresql.org/docs/17/transaction-iso.html#XACT-READ-COMMITTED) — other sessions see only committed data.
- [PostgreSQL 17: LOCK](https://www.postgresql.org/docs/17/sql-lock.html) — table-level locks held until the end of the transaction.
- [PostgreSQL 17: CREATE INDEX — Parameters](https://www.postgresql.org/docs/17/sql-createindex.html) — a unique index treats null values as distinct by default (`NULLS DISTINCT`).
- [PostgreSQL 17: Index Types — B-Tree](https://www.postgresql.org/docs/17/indexes-types.html#INDEXES-TYPES-BTREE) — an `IS NULL` condition can use a B-tree index.

(permission-service-database-configuration-see-next)=
## See next

Continue with {ref}`Authenticating with an OpenID Connect Identity Provider <permission-service-authentication-authenticating-with-an-openid-connect-identity-provider>` for inbound bearer-token validation and outbound service identity.

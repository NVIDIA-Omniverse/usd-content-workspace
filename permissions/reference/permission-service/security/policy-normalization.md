# Policy normalization — security assumptions

This document records the deliberate design decisions behind how policy text is normalized before it is stored
and evaluated, so reviewers do not re-open settled questions. It covers one attack surface: a policy whose
stored scopes and evaluated Cedar text spell the same resource differently, so that a policy is selected for a
request but does not match it during evaluation. For a `forbid`, that mismatch turns an intended `deny` into
`allow`.

## Scope

- **Producer:** `process_policy` in `crates/permission-core/src/lib.rs`, which parses the policy once,
  URL-encodes resource ids, normalizes `resource in` folder ids to a trailing `/` (`encode_hierarchy_entity_id`
  and `normalize_hierarchy_id`), normalizes the folder id of `resource is <T> in` the same way when
  it is a URL (`encode_type_hierarchy_entity_id`), and returns the normalized text, the inferred scopes
  (`infer_resource_scopes`), and the canonical hash.
- **Consumers:** every path that persists a policy —
  - REST single-policy creation (`process_policy` in `put_policy_api` in `crates/permission-service/src/http/policies.rs`)
    and batch creation (`process_policy` in `put_policy_batch_api`), both with the deployment's `POLICY_VALIDATION`
    setting;
  - system/init policies (`crates/permission-service/src/service/authorization.rs`);
  - the config-file backend (`ConfigFilePolicyStorage::parse` in `crates/permission-db/src/config_file.rs`).
  Evaluation parses the stored `Policy.text` (`authorization.rs`).
- **Upstream dependencies:** Cedar `in` semantics, and `encode_resource_url` in
  `crates/permission-core/src/util/encoding.rs`.

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Stored policy text | The normalized text from `process_policy`, in both PostgreSQL and config-file modes, on every write path, with `POLICY_VALIDATION` on or off | Scopes, evaluated text, and request ids share one spelling of every resource. |
| Canonical hash | Computed from the normalized policy, independent of `POLICY_VALIDATION` | The same text maps to the same record through the single and batch endpoints. |
| `resource in` folder id | Must be a valid absolute URL; normalized to a trailing `/` | A folder with and without `/` denotes the same subtree, as documented under *Policy language → Resource hierarchies*. |
| `resource is <T> in` folder id | Normalized and scoped like `resource in` when it is a URL; any other id is kept as written and gets no scope | The same subtree is enforced whether or not the head names a type, without rejecting policies that were accepted before. |
| `permissions:edit` resource of a `resource is <T> in` policy | Its resource-prefix scope, like a `resource in` policy | A folder-scoped editor manages the policies that apply inside that folder. |
| `resource ==` id | URL-encoded with the same encoder as request resource ids | An exact policy matches the request id it denotes, not only its literal spelling. |
| Raw policy text from a caller or the config file | Not evaluated | Raw text can differ from the stored scope, so a selected policy could fail to match. |

## Trust boundaries

- **Trusted:** operator-authored policies, from the config file, Helm init policies, or the REST management API.
- **Untrusted:** resource ids in authorization requests. They are encoded (`authorization.rs`) and
  expanded to folder ancestors that end in `/` (`resource_hierarchy_ancestors`, `lib.rs`) before
  storage lookup and evaluation.
- **Deployment assumption:** operators may write a folder URL in either spelling and expect the same
  enforcement in every storage backend and with policy validation on or off.
- **Consequence when violated:** if the evaluated text keeps the raw folder id `https://main/secret`, the policy
  is selected through its normalized scope `https://main/secret/`, but Cedar's `in` does not match
  `https://main/secret/plan.usd`. Its ancestors are `https://main/` and `https://main/secret/`, and Cedar `in`
  holds only for the same entity or an ancestor
  ([Cedar — `in` operator](https://docs.cedarpolicy.com/policies/syntax-operators.html#operator-in)). A broader
  `permit` then wins.

## Threat model

The realistic actor is an authenticated caller requesting a resource under a folder that an operator meant to
restrict with a `forbid`. The caller needs no special input; the policy's own spelling causes the bypass.

Goals:

- One policy text yields the same decision in PostgreSQL and config-file modes.
- One policy text yields the same decision with policy validation on and off.
- Both documented folder spellings enforce the same restriction.

Non-goals:

- Normalizing resource ids inside `when`/`unless` conditions. Only the policy head's resource constraint is
  normalized.
- Rewriting rows stored before normalization applied to every write path. Such rows keep their raw text.
  Re-submitting the same text inserts a normalized row next to the raw one, and the raw row remains until an
  operator deletes it.

## Design and rationale

**Decision: store the normalized text in every backend.** The batch and system-policy paths stored
`ProcessedPolicy.text`. The config-file backend stored the raw YAML text next to scopes inferred from the
normalized form, so config-file mode reported `allow` where PostgreSQL mode reported `deny`.
`ConfigFilePolicyStorage::parse` in `config_file.rs` now stores `processed.text`. Fixing this at storage time, not
evaluation time, keeps one canonical text per policy and lets the policy-set cache key on it.

**Decision: treat `resource is <T> in <Type>::"<url>"` as a hierarchy scope.** Cedar keeps the folder of an
`is … in` head under `in.entity` in its JSON form, not under `entity`
([Cedar — JSON policy format](https://docs.cedarpolicy.com/policies/json-format.html)), so the encoder used to skip
it, and no resource-prefix scope was inferred. Evaluation attaches folder ancestors to the request resource only for
policies with a resource-prefix scope (`crates/permission-service/src/service/authorization.rs`), so such a
policy never matched a nested resource, even when written with the canonical folder id. A `forbid` written this way
did not apply, and a broader `permit` allowed the request. The folder id is now normalized with the same function as
`resource in`, and the scope is inferred when the id is in that normalized form (`is_normalized_hierarchy_entity` in
`crates/permission-core/src/lib.rs`, called by `infer_resource_scopes`). Because of that normalization, a URL that names a single
resource, such as `object::"https://main/docs/a.usd"`, becomes the folder `https://main/docs/a.usd/`, and the policy no
longer applies to `a.usd` itself; a policy for one resource must use `resource == <Type>::"<url>"`.

**Decision: do not reject `is … in` heads whose id is not a URL.** `resource in` rejects such ids
(`normalize_hierarchy_id`), but `is … in` accepted them before, and they match by equality (a policy on
`object::"abc"` applies to a request on exactly `object::"abc"`). Rejecting them would make policy writes and config
files that work today fail, so they are stored as written and stay global for the resource scope, as before.

**Decision: a folder-scoped `permissions:edit` grant covers `is … in` policies.** The edit check uses a policy's
resource scope, or its resource-prefix scope when it has none (`crates/permission-service/src/http/policies.rs` for delete; the create paths pass the inferred scopes). Before this change an `is … in` policy presented no
resource, so only an editor with an unconstrained grant could manage it. It now presents its folder, exactly like a
`resource in` policy. The policy can only apply to resources inside that folder, which is what the folder-scoped
grant delegates.

**Decision: normalization does not depend on `POLICY_VALIDATION`.** `POLICY_VALIDATION` controls only whether a
policy is checked against the scopes inferred from its head. The single-policy endpoint obtained the normalized
text only from the validation step, so with validation off it stored the raw text and hashed it, while its scope
columns were normalized. A raw `forbid` on `https://main/secret` was then selected but never matched, and the
same text sent through the batch endpoint created a second record. The single-policy endpoint now runs the same
`process_policy` call as the batch endpoint (`policies.rs`) and stores its text, scopes, and hash.

## Accepted trade-offs

- **Policies are returned in normalized form.** The policy-listing and diagnostics endpoints return the
  normalized text, for example with a trailing `/` added and comments removed, not the text as submitted or as
  written in the YAML. This is the same in PostgreSQL and config-file modes and with validation on or off. The
  REST write endpoints trim the separate `comment` field and store an empty one as unset (`normalize_comment` in
  `policies.rs`); config-file policies and system policies from `database.init` keep it as written.
- **Existing PostgreSQL rows are not rewritten.** An `is … in` policy created before this change keeps its stored
  text and has no resource-prefix scope, so it still does not match nested resources. The `policies` table can be very
  large, so there is no backfill. Re-submitting alone does not replace the old row: text already in canonical form
  hits the upsert on the policy hash, which keeps the stored scopes (`crates/permission-db/src/postgres.rs`), and any other spelling now normalizes to a different hash and is stored as a second row. Operators
  delete each affected policy and create it again. Config-file policies and system policies from `database.init` are processed again at every
  startup (`ConfigFilePolicyStorage::parse` in `config_file.rs`; `postgres.rs` replaces system policies at
  startup) and need no action.
- **Non-URL `is … in` ids stay global.** They are fetched for every request of their action and principal, as before.
- **No migration of raw rows.** Deployments that ran the single-policy endpoint with `POLICY_VALIDATION=false`
  may hold rows whose text is not normalized. They are not rewritten automatically. Re-submitting the same text
  stores a normalized record next to the raw one; the operator then deletes the raw record. Accepted because
  `POLICY_VALIDATION` defaults to `true` and is not exposed as a Helm value.

## Tests that lock this in

- `crates/permission-db/src/tests.rs`: `test_config_file_policy_text_matches_normalized_hierarchy_scope` shows
  that a config-file policy's stored text carries the normalized folder id.
- `crates/permission-service/src/tests.rs`:
  - `test_authorization_config_file_in_scope_forbid_ignores_trailing_slash` shows that a config-file `forbid` on
    `https://main/secret` and on `https://main/secret/` both deny `https://main/secret/plan.usd` under a broader
    `permit` on `https://main/`.
  - `test_put_policy_without_validation_normalizes_hierarchy_forbid` shows the same for a `forbid` added through
    `PUT /v1beta/policies/` with validation off, and that the batch endpoint then reports the same record with
    `created: false`.
  - `test_put_policy_without_validation_encodes_exact_resource` shows that an exact resource id with a space is
    stored encoded and matches the request with validation off.
  - `test_put_policy_without_validation_reput_updates_same_record` shows that re-submitting a policy with other
    formatting updates the same record with validation off, and
    `test_put_policy_without_validation_order_guard_checks_stored_order` shows that the order guard then checks
    that record's stored order.
  - `test_put_policy_without_validation_normalizes_is_in_forbid` shows that an `is … in` `forbid` is stored with
    the normalized folder id and denies a nested resource with validation off.
  - `test_put_policy_without_validation_returns_normalized_text` shows that the returned text is the normalized
    form, without Cedar comments or extra whitespace.
  - `test_authorization_config_file_is_in_scope_forbid_applies_to_descendants` shows that an `is … in` `forbid`
    on either folder spelling denies a nested resource under a broader `permit`, and
    `test_authorization_is_in_scope_matches_descendants_of_its_type` shows that it matches only nested resources of
    its type.
  - `test_edit_permissions_hierarchy_scoped_applies_to_is_in_policies` shows that a folder-scoped editor can create
    and delete `is … in` policies inside the folder and not outside it.
- `crates/permission-core/src/tests.rs`:
  - `test_infer_policy_scopes_in_hierarchy_normalizes_trailing_slash` covers scope inference.
  - `test_process_policy_without_validation_hash_matches_stored_text` shows that the canonical hash equals the
    hash of the stored normalized text, so the record looked up before a write is the record the write targets.
  - `test_process_policy_is_in_hierarchy_normalizes_url_and_infers_prefix` and
    `test_process_policy_is_in_non_url_is_kept_unchanged` cover `is … in` normalization and scope inference;
    `test_process_policy_is_in_url_of_a_single_resource_denotes_a_folder` covers a URL that names one resource.

## See also

- Service documentation: *Policy language → Resource hierarchies*, *Policy management*, and
  *Database configuration → Config File Mode*.
- [security/url-remapper.md](url-remapper.md) — canonical id matching for rewrite rules.
- [Cedar — `in` operator](https://docs.cedarpolicy.com/policies/syntax-operators.html#operator-in)

# Meta-permission hierarchy — security assumptions

This document records the deliberate design decisions behind how the service resolves a resource's folder
hierarchy for meta-permission checks, so reviewers do not re-open settled questions. It covers one attack
surface: which `resource in <Type>::"<url>/"` meta-policies apply to a resource, and therefore who may view and
edit the permissions of that resource. It also records how the policy listing's `scope=inherited` mode resolves
the same hierarchy.

## Scope

- **Producer:** `get_meta` in `crates/permission-service/src/service/authorization.rs` (`permissions`
  branch), `meta_hierarchy_for_resource` (kind lookup), `evaluate_meta_decision` (hierarchy), and `hierarchy_prefixes`. `resolve_inherited_prefixes` in
  `crates/permission-service/src/http/policies.rs` (per-service path, global path).
- **Consumers:** the `permissions:view` gate on authorization requests that probe another principal
  (`ensure_permissions_can_be_viewed`), the `permissions:edit` check on policy writes
  (`ensure_permissions_can_be_changed`), client authorization requests for `permissions:*` actions, and
  `GET /v1beta/policies/?scope=inherited`.
- **Upstream dependencies:** resource type metadata. Kinds are unique across services: the
  `ux_metadata_resource_types_type` unique index in PostgreSQL (`crates/permission-db/src/postgres.rs`) and
  `validate_unique_resource_types` for metadata files (`crates/permission-db/src/lib.rs`, called through
  `MetadataConfig::validate` from `ConfigFileMetadataStorage::parse` and `set_system_metadata` in
  `crates/permission-db/src/config_file.rs`, and from the service's `set_system_metadata` before seeding).

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Resource evaluated by a meta check | The real resource of the request or of the edited policy | Meta-policies can be scoped to a single resource or a folder subtree exactly like ordinary policies. |
| Parent type for meta checks | Resolved from the resource kind alone, through its registration in whichever service registers it | The intrinsic `permissions` service registers no resource types, so there is no per-service registration to use. |
| Uniqueness of that registration | One service per kind, enforced by both storage backends | The kind lookup has exactly one answer, the owning service's `parentType`. |
| Unregistered kind, or no `parentType` | Ancestors are typed with the resource's own kind (`parent_kind()`, `crates/permission-db/src/lib.rs`) | Same fallback as ordinary authorization; no ancestor is invented. |
| Caching | The resolved `Meta` is cached under `(permissions, kind)`; resource-type writes and service deletes clear the `permissions` entries (`invalidate_meta_caches` in `crates/permission-service/src/http/metadata.rs`), and so do metadata change events on other replicas; see [security/meta-permission-caching.md](meta-permission-caching.md) | Repeated meta checks avoid a metadata query on every request. |
| `scope=inherited` listing with an `action` filter | Parent type resolved through `(action.service, kind)`, the same lookup authorization uses; `permissions:*` filters use the kind lookup above | The listing returns the hierarchy policies the matching authorization request would evaluate. |
| `scope=inherited` listing without an `action` filter or with `action=NULL` | Parent type resolved through the kind lookup above | No service is named, and kinds are unique. |

## Trust boundaries

- **Untrusted:** the resource in an authorization request or a policy, and every query parameter of
  `GET /v1beta/policies/`.
- **Trusted:** resource type metadata, including `parentType`. Only callers with `permissions:meta:write` can
  change it, and the storage backends reject a kind registered by a second service.
- **Deployment assumption:** `permissions:meta:write` is granted only to administrators who may also change
  which meta-policies cover a resource. If it is granted broadly, a caller can change a type's `parentType` and
  so move the type under or out of folder-scoped meta-policies.
- **Consequence if kinds were not unique:** the kind lookup could return another service's `parentType`, and a
  folder-scoped meta-policy could cover, or stop covering, resources it was not written for. Both backends
  prevent this, so the lookup is well defined.

## Threat model

The realistic attackers are an authenticated caller who holds a folder-scoped `permissions:view` or
`permissions:edit` grant and tries to use it outside that folder, and a caller who tries to escape a
folder-scoped meta-policy by naming an action of a service that does not register the resource's type.

Goals:

- A folder-scoped meta-policy covers exactly the resources under that folder whose type declares the folder
  type as its parent, whatever action is probed.
- The probed action's service cannot change which meta-policies apply to a resource.
- The `scope=inherited` listing reflects the hierarchy policies that authorization would evaluate for the
  filtered action, so administrators do not review the wrong set.

Non-goals:

- Per-service hierarchies for meta-permissions. Meta-permissions protect a resource's permissions as a whole,
  not one service's view of the resource.
- Hiding policies through the listing. The listing is gated by `permissions:view` and is a scope filter, not an
  authorization query.

## Design and rationale

**Decision: meta checks resolve the parent type from the resource kind alone.** `get_meta` routes every action
of the `permissions` service to `meta_hierarchy_for_resource` (`authorization.rs`), which looks the type
up with `get_resource_type_by_kind` and builds a synthetic `Meta` under the `permissions` service.
`evaluate_meta_decision` uses that `Meta` for every meta check. A per-service lookup is impossible here,
because `permissions` owns no resource types: it would always fall back to the resource's own kind, and a
`permissions:view` grant on `Folder::"<url>/"` would never cover an `object` under that folder.

**Decision: the probed action's service plays no part.** The `permissions:view` gate evaluates the probed
resource, not the probed action's service. An ordinary authorization request for an action whose service does
not register the resource's type types the ancestors with the resource's own kind, while the meta check types
them with the owning service's `parentType`. This is intentional: if the meta check followed the probed
service, a caller could pick an action of a service that does not register the type and so escape a
folder-scoped `forbid` meta-policy, or fall outside a folder-scoped grant.

**Decision: global resolution is safe because kinds are unique.** A kind can be registered by at most one
service (`postgres.rs`, `config_file.rs`), so the kind lookup returns the owning service's
registration and nothing else. In PostgreSQL mode, registering a kind under a second service fails with
`409 Conflict` instead of silently changing the hierarchy, and a config file that registers a kind under two
services is rejected when it is loaded.

**Decision: the `scope=inherited` listing follows the filtered action's service.** When the `action` filter
names a service, `resolve_inherited_prefixes` calls the same `get_meta` that authorization uses
(`policies.rs`), so the listed hierarchy policies are the ones authorization would fetch for that action,
including the meta-permission behavior for `permissions:*` filters. Without a service (no filter, or
`action=NULL`), it keeps the kind lookup (`policies.rs`). Previously the listing always used the kind lookup,
so a filter on an action whose service does not register the type listed `Folder`-scoped policies that
authorization never evaluates for that action, and missed the `object`-scoped ones it does.

## Accepted trade-offs

- **Meta checks and service authorization can type a resource's ancestors differently.** For an action whose
  service does not register the resource's type, the service policies use the resource's own kind and the
  meta-policies use the owning service's `parentType`. Status: accepted; re-raised findings about this
  difference should be closed with a reference to this document.
- **Changing `parentType` changes meta-policy coverage.** Updating a resource type's `parentType` immediately
  moves its resources under or out of folder-scoped meta-policies. This follows from trusting resource type
  metadata and is gated by `permissions:meta:write`. Status: accepted.
- **The listing reads cached metadata.** With an `action` filter, the listing resolves the hierarchy through
  the metadata cache, so after a resource-type change it can use the old `parentType` for as long as
  authorization does. Status: accepted.

## Tests that lock this in

- `test_edit_permissions_hierarchy_scoped`, `test_edit_permissions_hierarchy_scoped_with_url_remapper`, and
  `test_check_user_access_probe_matches_hierarchy_with_remapper` in `crates/permission-service/src/tests.rs`.
- `test_get_policies_scope_inherited_resolves_parent_type_per_action_service`,
  `test_get_policies_scope_inherited_matches_diagnostics_for_cross_service_action`,
  `test_get_policies_scope_inherited_resolves_parent_type_globally_without_action`, and
  `test_get_policies_scope_inherited_resolves_parent_type_globally_for_null_action` in
  `crates/permission-service/src/tests.rs`.
- `test_replace_service_resource_types_cross_service_kind_conflicts` in `crates/permission-service/src/tests.rs`,
  and `test_set_resource_type_meta_cross_service_conflict` and
  `test_validate_unique_resource_types_rejects_cross_service_duplicate` in `crates/permission-db/src/tests.rs`.

## See also

- `crates/permission-service/src/service/authorization.rs`, `crates/permission-service/src/http/policies.rs`
- [security/meta-permission-caching.md](meta-permission-caching.md) — caching and invalidation of meta-permission
  checks.
- [security/policy-order-guard.md](policy-order-guard.md) — the `permissions:edit` checks on policy writes.
- [security/policy-listing-filters.md](policy-listing-filters.md) — the other caller-supplied filters of
  `GET /v1beta/policies/`.

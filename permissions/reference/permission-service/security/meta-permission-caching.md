# Meta-permission caching — security assumptions

This document records the deliberate design decisions behind how the service caches its own meta-permission checks
(`permissions:edit`, `permissions:view`, and the other `permissions:*` actions), so reviewers do not re-open settled
questions. It covers one attack surface: a cached hierarchy lookup or decision that outlives the resource-type
metadata it was computed from, so that a folder-scoped `permissions:edit` or `permissions:view` grant keeps applying,
or stops applying, after an administrator changed or removed the resource type.

## Scope

- **Producer:** `crates/permission-service/src/service/authorization.rs`: `get_meta` routes `permissions` actions to
  `meta_hierarchy_for_resource`, which resolves the resource's parent type by kind and caches it; `evaluate_meta_decision` caches the decision. `MetadataCache` in
  `crates/permission-service/src/cache.rs` skips inserts that race an invalidation.
- **Invalidation:** `crates/permission-service/src/http/metadata.rs` (`invalidate_meta_caches`, called by
  `delete_service_metadata`, `replace_service_resource_types`, `put_resource_metadata`, and
  `delete_resource_metadata`) and `crates/permission-service/src/events/consumer.rs` (`apply_metadata_invalidation`)
  for other replicas.
- **Consumers:** the policy management endpoints and the self-or-cross-principal view gate, which call the meta
  checks before reading or writing policies.
- **Upstream dependencies:** the resource-type metadata stored in PostgreSQL (or the config file), and the
  `omni.permissions.meta.changed` events published by every replica.

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Hierarchy lookup | Resolved from the resource kind alone, because `permissions` owns no resource types (`authorization.rs`) | A meta check walks the same parent folders as authorization of the resource's own service. |
| Cache keys | Metadata under `("permissions", <kind>)`; decisions under the `permissions:*` action (`authorization.rs`) | One service-wide invalidation of `permissions` clears every meta-check entry. |
| Cache lifetime | Metadata cache `1h` (`METADATA_CACHE_TTL`), evaluation cache `15min` (`EVALUATION_CACHE_TTL`) (`CacheArgs` in `crates/permission-service/src/cache.rs`) | An expired decision is recomputed from the cached hierarchy, so without invalidation staleness lasts up to the metadata TTL. |
| Local invalidation | Resource-type writes and service deletes clear both caches for `permissions`, the metadata cache first (`invalidate_meta_caches` in `metadata.rs`) | A changed or removed parent type applies to the next meta check. |
| Concurrent lookups | A hierarchy read from storage before an invalidation is not cached, nor visible to other requests (`authorization.rs`; `MetadataCache::set` in `cache.rs`) | A request that raced the write cannot put the old parent type back for the metadata TTL. |
| Cross-replica invalidation | Every `omni.permissions.meta.changed` event except `entity = action` clears both caches for `permissions` (`apply_metadata_invalidation` in `consumer.rs`) | Other replicas apply the change without waiting for the TTL. |

## Trust boundaries

- **Trusted:** the metadata written through the metadata API by callers holding `permissions:meta:write`, and the
  operator-authored meta-permission policies.
- **Untrusted:** the caller of the policy endpoints, who chooses the resource the meta check runs against.
- **Deployment assumptions:** multi-replica deployments enable the event consumer
  (`notifications.consumer.enabled`); otherwise other replicas only pick up metadata changes after the cache TTL.
- **Consequences when an assumption is violated:** a replica without the consumer keeps the old parent type for up
  to the metadata TTL, so a folder-scoped grant can still allow edits of a resource type that no longer has that
  parent, or still deny edits of one that just gained it.

## Threat model

- **Attacker:** a caller holding a folder-scoped `permissions:edit` or `permissions:view` grant who keeps using it
  after an administrator removed or re-parented the resource type it depended on.
- **Goals:** a resource-type change or a service delete affects meta checks on every replica as soon as the
  replica processes it.
- **Non-goals:** zero staleness during a notification outage or with the consumer disabled; the cache TTL bounds
  it. Action changes do not change parent types and do not clear meta-check entries.

## Design and rationale

- **Decision: clear the `permissions` caches on every resource-type write and on service deletes.** Deleting a
  service also deletes its resource types (`crates/permission-db/src/postgres.rs`), so it changes parent types
  exactly like a resource-type delete (`delete_service_metadata` in `metadata.rs`). Clearing the whole `permissions` service is simpler than
  tracking which kinds changed, and meta-check entries are cheap to recompute.
- **Decision: on other replicas, clear the `permissions` caches for every metadata event except an action
  change.** The check compares the event's `entity` with `action` instead of listing the entities that matter, so an
  unknown or missing `entity`, for example from a newer publisher, fails safe and clears the entries
  (`apply_metadata_invalidation` in `consumer.rs`).
- **Decision: clear the metadata cache before the evaluation cache.** A meta check that misses the evaluation
  cache recomputes the decision from the cached hierarchy. If the evaluation cache were cleared first, a check
  between the two clears would recompute the decision from the old hierarchy and cache it for the evaluation TTL.
  Every metadata write handler and the event consumer use this order (`invalidate_meta_caches` and the write
  handlers in `metadata.rs`; `apply_metadata_invalidation` in `consumer.rs`).
- **Decision: skip metadata inserts that race an invalidation.** moka applies an `invalidate_entries_if` predicate
  only to entries written before the predicate was registered, and `invalidate_all` keeps entries written after it
  ran (moka 0.12.10 [`sync_base/invalidator.rs`](https://github.com/moka-rs/moka/blob/v0.12.10/src/sync_base/invalidator.rs),
  [`future/base_cache.rs`](https://github.com/moka-rs/moka/blob/v0.12.10/src/future/base_cache.rs)).
  So a lookup that read the old parent type before a write committed, but inserted it after the write cleared the
  cache, would survive. Every invalidation advances a generation counter first; a lookup captures the generation
  before its storage read, and the insert is skipped when the generation changed. `MetadataCache::set` holds
  `generation_lock` shared while it checks the generation and inserts, and `advance_generation` takes it
  exclusively, so an invalidation cannot start between the check and the insert. Inserting first and removing the
  entry when the generation had moved would leave the old parent type readable in between: a meta check that read it
  would evaluate with the old hierarchy and cache that decision under the current evaluation generation. One counter
  covers all services: a write to any service makes concurrent lookups of other services skip a single insert, which
  only costs a recomputation.

## Accepted trade-offs

- **Service metadata updates on other replicas also clear meta-check entries (accepted).** An `entity = service`
  event is sent for both updates and deletes; telling them apart would save only a recomputation after a rare
  administrative write.
- **Meta checks resolve the parent type by kind, not by the resource's service (accepted).** Resource-type kinds are
  unique across services, and `permissions` owns no resource types of its own.

## Tests that lock this in

- `crates/permission-service/src/cache.rs`: `metadata_set_keeps_value_without_invalidation`,
  `metadata_set_drops_value_read_before_invalidation`, and
  `metadata_set_never_exposes_value_older_than_a_concurrent_invalidation`, which runs `set` and `invalidate_service`
  at the same time 2,000 times and fails when the metadata is visible at any point after `invalidate_service`
  returned.
- `crates/permission-service/src/events/consumer.rs`: `metadata_event_invalidates_named_service`,
  `metadata_event_invalidates_meta_permission_caches_unless_action`.
- `crates/permission-service/src/tests.rs`: `test_edit_permissions_hierarchy_scoped`,
  `test_delete_service_clears_cached_edit_permissions_hierarchy`.

## See also

- `docs/service/docs/metadata.md`, "Overview" and "Parent type for resource hierarchies".
- `docs/service/docs/notifications.md`, "Consuming change events (cross-replica cache invalidation)".
- `security/principal-id-resolution.md` for the per-service metadata caches used by authorization.

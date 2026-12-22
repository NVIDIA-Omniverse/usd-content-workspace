# Evaluation cache consistency — security assumptions

This document records the deliberate design decisions that keep the evaluation cache from serving a decision computed
from policies or metadata that were already replaced, so reviewers do not re-open settled questions. It covers two
attack surfaces: a revoked `permit` or a newly added `forbid` that is not enforced because a request that was in flight
during the write stored its old decision after the write invalidated the cache, and one that is not enforced because a
replica that did not handle the write never learns about it.

## Scope

- **Producer:** `crates/permission-service/src/cache.rs` (`EvaluationCache`: `generation`, `set`,
  `advance_generation`, `invalidate`, `invalidate_service`, `invalidate_all`).
- **Consumers that write decisions:** `crates/permission-service/src/service/authorization.rs` — `authorize`
  (captures the generation, then stores the decision), `authorize_batch` (captured into `RequestCtx`, stored by
  `evaluate_batches_parallel` and `evaluate_uncached_action`), and `evaluate_meta_decision` for
  the `permissions:*` gates (captures the generation, then stores the decision). Each records a decision that was not stored
  in the `evaluation.cache.stale_write` counter (`crates/permission-service/src/metrics.rs`). The diagnostics
  endpoints do not write the evaluation cache.
- **Invalidation sources:** policy writes (`crates/permission-service/src/http/policies.rs`: `put_policy_api`,
  `put_policy_batch_api`, `delete_policy_api`), metadata writes (`crates/permission-service/src/http/metadata.rs`), and
  change events from other replicas (`crates/permission-service/src/events/consumer.rs`:
  `apply_permission_invalidation`, `apply_metadata_invalidation`).
- **Event publishing at shutdown:** `crates/permission-service/src/events/publisher.rs` (`spawn_publish`,
  `wait_for_pending_events`), the `event_tasks` tracker in `AppState` (`crates/permission-service/src/state.rs`), and
  `run_service` in `crates/permission-service/src/main.rs`, which waits for pending publishes before it exits.
- **Deployment guard:** `helm/permission-service/templates/_helpers.tpl` (`permissions.validateReplicaCacheInvalidation`,
  `permissions.autoscalingReplicas`), included by `helm/permission-service/templates/deployment.yaml`; it reads
  `database.type`, `replicaCount`, `autoscaling.enabled`, `autoscaling.maxReplicas`,
  `notifications.publisher.enabled`, and `notifications.consumer.enabled`.
- **Upstream dependency:** `moka` 0.12.10 (`moka::future::Cache`).

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Cache lifetime | `EVALUATION_CACHE_TTL` (default `15min`), `EVALUATION_CACHE_SIZE` (default `10000`) | Bounds how long any stale entry can live. |
| Explicit invalidation | Every policy or metadata write and every received change event invalidates the affected entries | Policy changes take effect without waiting for the TTL. |
| Invalidation generation | A process-wide counter advanced by every invalidation under an exclusive lock, before the cache is invalidated | Lets a writer of a decision detect that an invalidation happened after it started reading. |
| Decision write | Stored only when the generation is unchanged since before the request read metadata or policies; the check and the insert hold the lock shared, so the generation cannot advance between them | A decision computed from data read before a write is never visible after that write's invalidation. |
| Multiple replicas | In Postgres mode, the chart fails to render when `replicaCount`, or `autoscaling.maxReplicas` with `autoscaling.enabled`, is above `1` unless `notifications.publisher.enabled` and `notifications.consumer.enabled` are both `true` | Cross-replica invalidation needs both the publisher and the consumer configured, and the consumer connected; the chart checks only the configuration. |
| Change events at shutdown | After the servers drain, the service waits up to 2 seconds for change events that are still being published before it exits | A write acknowledged at the end of a pod's life still invalidates the caches of the other replicas. |

## Trust boundaries

- **Trusted:** the policy store and metadata store as of the moment they are read, and the change events received from
  other replicas.
- **Deployment assumptions:** each replica keeps its own in-memory cache; cross-replica invalidation relies on every
  replica publishing its writes and consuming the others' change events, and on the consumer staying connected. The
  chart enforces that publishing and consuming are configured whenever it can run more than one replica in Postgres
  mode; it cannot enforce that the consumer is connected, nor scaling done outside the chart.
- **Consequences when an assumption is violated:** a replica that misses a change event serves its cached decisions
  until the TTL expires. The guard against in-flight requests does not change that; it only ensures that the
  invalidations a replica does perform are not undone by requests that were already in flight.

## Threat model

- **Attacker:** a principal whose access is being revoked and who keeps sending authorization requests, or simply a
  normal request that happens to overlap a policy write.
- **Goals:** after a write commits and invalidates the cache on a replica, no decision computed from the old data is
  served from that replica's cache.
- **Non-goals:** atomicity across replicas (bounded by event delivery and the TTL); the metadata cache's own
  consistency, which uses a generation guard of the same kind (see `security/meta-permission-caching.md`); making a
  request that started before the write
  return the new decision (it returns the decision it computed, it just does not cache it).

## Design and rationale

- **Decision: guard every evaluation-cache write with an invalidation generation.** `moka` applies
  `invalidate_entries_if` only to entries whose `last_modified <= registered_at`
  (`moka-0.12.10/src/future/invalidator.rs`; the sync variant has the same check in
  `src/sync_base/invalidator.rs`) and `invalidate_all` only to entries written before the invalidation time
  (`src/future/base_cache.rs`). A request that reads policies before a write and inserts its
  decision after the write's invalidation would therefore keep a stale entry for the whole TTL. `moka` offers no insert
  that is conditional on invalidations (see
  [`moka::future::Cache`](https://docs.rs/moka/0.12.10/moka/future/struct.Cache.html#method.invalidate_entries_if)),
  so the service tracks invalidations itself (`EvaluationCache`'s `generation` field in `cache.rs`).
- **Decision: capture the generation before the first metadata or policy read.** Each path that writes a decision
  takes the snapshot before `get_meta`, `prefetch_meta_cache`, or `meta_hierarchy_for_resource`
  (`authorization.rs`). `EvaluationCache::set` requires the snapshot, so a new write path cannot
  forget it. The snapshot covers a metadata change (such as a new `idClaim` or `evaluationPriority`) because every
  metadata write handler in `http/metadata.rs` invalidates the metadata cache before the evaluation cache, and so does
  the change-event consumer (`apply_metadata_invalidation` in `events/consumer.rs`). A request that takes its snapshot
  before the evaluation-cache
  invalidation does not cache its decision, and one that takes it afterwards finds the metadata cache entry already
  removed and reads the new metadata. A request that read the old `Meta` from the database before the write cannot
  store it in the metadata cache after the metadata invalidation either: `MetadataCache` keeps its own generation,
  `get_meta` and `meta_hierarchy_for_resource` take a snapshot before the storage read (`authorization.rs`), and `MetadataCache::set` skips the entry when that generation moved, under the same kind of lock as
  `EvaluationCache::set`.
- **Decision: make the generation check and the insert atomic with respect to invalidations.** `set` holds
  `generation_lock` shared while it checks the counter and inserts; `advance_generation` takes it exclusively, and
  every invalidation advances the counter before it registers the `moka` invalidation. An invalidation therefore
  advances the counter either before a `set` checks it, and the decision is skipped, or after the insert completed,
  and the `moka` invalidation registered next hides the entry. Inserting first and removing the entry when the counter
  had moved would leave it readable in between: a concurrent request could return the stale decision, and a meta
  check could read stale metadata from the metadata cache and cache a decision built from it under the current
  evaluation generation. Checking only before the insert, without the lock, would leave a window between the check and
  the insert. The lock is a `tokio::sync::RwLock` because `set` holds it across the awaited `moka` insert, and Tokio's
  lock is write-preferring, so a stream of writes cannot starve an invalidation
  ([`tokio::sync::RwLock` 1.48.0](https://docs.rs/tokio/1.48.0/tokio/sync/struct.RwLock.html)). `get` takes no lock.
  `moka` timestamps inserts and invalidations with the same clock (`src/future/base_cache.rs`).
  `invalidate_entries_if` hides entries with `last_modified <= registered_at`
  (`moka-0.12.10/src/future/invalidator.rs`), so an insert that completed before the advance is always hidden.
  `invalidate_all` hides only entries with `entry_ts < valid_after` (`is_invalid_entry` in `src/future/base_cache.rs`),
  so an insert with exactly its timestamp stays visible. That needs the insert, the lock handoff, the advance, and the
  `invalidate_all` timestamp within one tick of `moka`'s clock, the elapsed `std::time::Instant` since the cache was
  built (`Clock::now` in `src/common/time/clock.rs`).
- **Decision: advance the generation inside `EvaluationCache`.** Every invalidation source, including the change-event
  consumer that invalidates on other replicas, goes through `invalidate`, `invalidate_service`, or `invalidate_all`,
  so all of them protect against in-flight requests without extra code.
- **Decision: refuse to render a multi-replica Postgres deployment without change events.** A replica invalidates its
  caches only for its own writes and for the change events it consumes, and a replica publishes events only when
  `notifications.publisher.enabled` is set (`publish_permission_event` in
  `crates/permission-service/src/events/publisher.rs` returns early without an event client). With more than one
  replica and either side disabled, a revoked `permit` keeps being served by the other replicas until
  `config.evaluationCacheTtl` (default `15min`) expires. `permissions.validateReplicaCacheInvalidation` therefore
  fails rendering when the highest replica count the chart allows is above `1` — `replicaCount`, or
  `autoscaling.maxReplicas` when `autoscaling.enabled` is set, since the autoscaler may reach it — and the two
  notification switches are not both `true`. Requiring only the consumer would let a deployment pass the check while
  no replica publishes anything to consume. The check fails rendering rather than only documenting the requirement,
  because the misconfiguration is otherwise silent: every replica keeps answering, and only some answers are stale.
- **Decision: wait for pending change events before exiting.** A write returns its response once it is persisted, and
  its change event is published by a background task (`spawn_publish`). On `SIGTERM`, the service keeps serving
  writes until its connections drain, so the last writes of a pod can finish moments before it exits. Without waiting,
  the runtime shutdown drops those tasks: the caller gets a success response, the other replicas never invalidate,
  and they serve the old decision, such as a revoked `permit`, until `config.evaluationCacheTtl` expires. The loss is
  also silent, because a dropped task never logs `Failed to publish` or records `notification.publish.count`.
  `spawn_publish` therefore runs every publish on the `event_tasks` tracker, and `run_service` calls
  `wait_for_pending_events` after the servers stop and before the telemetry export.

## Accepted trade-offs

- **The generation is global (accepted).** Any invalidation, even one for another service or principal, stops
  in-flight evaluations from caching their decisions. Under frequent writes the hit rate drops briefly; decisions stay
  correct. Per-service counters do not fit, because invalidations are keyed by principal, action, or resource, not by
  service. The effect grows with the time from the snapshot to the write: with W invalidations per second seen by a
  replica, including those from other replicas' change events, and d seconds from the snapshot to `set`, about
  1 − e^(−W·d) of the misses are not cached. At W = 10/s that is about 5% for a 5 ms request and about 86% for a
  200 ms batch, which takes one snapshot for the whole request. The `evaluation.cache.stale_write` counter shows how
  many decisions this drops, with `reason` `skipped`.
- **Invalidations wait for inserts in progress (accepted).** An invalidation waits only for `set` calls that already
  hold the lock. The lock is never held across a storage read or a policy evaluation, so the wait is bounded by one
  `moka` insert per concurrent writer.
- **Ordering relies on one monotonic clock (accepted).** The argument above assumes `moka` timestamps inserts and
  invalidations from the same monotonic clock, and that the `SeqCst` counter operations are consistent with it across
  threads. `moka` does not document cross-thread ordering of its timestamps. It also accepts the `invalidate_all` case
  that falls within one clock tick.
- **Config-file mode is exempt from the replica guard (accepted).** The config-file storage rejects every write
  (`crates/permission-db/src/config_file.rs`), and the files are loaded only at startup, so replicas cannot diverge
  through writes. A configuration change rolls the pods; until every pod restarted, replicas may serve different
  configurations, as described in `security/config-file-loading.md`.
- **The guard checks configuration, not connectivity (accepted).** A replica whose consumer stream is disconnected,
  or whose Notification Service drops events, still serves cached decisions until the TTL expires. The cache TTL
  bounds that window, and the `notification.consume.connected` gauge shows a replica stuck at `0`.
- **Change events still pending 2 seconds after the drain are dropped (accepted).** The wait is bounded so the pod
  still exits within `terminationGracePeriodSeconds`; a publish that is slow, for example because the Notification
  Service is unreachable or the token refresh and retry take longer, is dropped when the service exits. The service
  then logs `<n> change events were not published within 2s; dropping them` at `warn` level, and the other replicas
  serve cached decisions until the TTL expires, as for any missed event.
- **Scaling outside the chart is not checked (accepted).** `kubectl scale`, an autoscaler not rendered by this
  chart, or manifests rendered with other values bypass the guard. Operators who scale the Deployment that way must
  enable both notification switches themselves.
- **Existing multi-replica releases without change events fail to upgrade (accepted).** A release that already ran
  `replicaCount` above `1` without both switches stops rendering after the chart upgrade. There is no opt-out value:
  such a deployment serves stale decisions, and the fix is to enable publishing and consuming or to run one replica.

## Tests that lock this in

- `crates/permission-service/src/cache.rs`: `set_stores_decision_when_no_invalidation_intervened`,
  `set_skips_decision_computed_before_matching_invalidation`,
  `set_skips_decision_computed_before_service_invalidation`, `set_skips_decision_computed_before_full_flush`,
  `set_skips_decision_computed_before_unrelated_invalidation`, `set_stores_decision_computed_after_invalidation`, and
  `set_never_keeps_a_decision_older_than_a_concurrent_invalidation`, which runs `set` and `invalidate_all` at the
  same time 2,000 times and fails when the decision is visible at any point after `invalidate_all` returned;
  `set_reports_stored_for_current_snapshot` and `set_reports_skipped_for_stale_snapshot` for the outcome `set`
  reports.
- `crates/permission-service/src/events/consumer.rs`: `permission_event_rejects_decision_computed_before_it`,
  `metadata_event_rejects_decision_computed_before_it`.
- `crates/permission-service/src/events/publisher.rs`:
  `wait_for_pending_events_lets_publishes_finish_within_timeout` and
  `wait_for_pending_events_stops_waiting_after_timeout` for the bounded wait;
  `crates/permission-service/src/tests.rs`: `test_pending_change_events_are_published_before_exit`, which fails when
  `spawn_publish` runs a publish outside the `event_tasks` tracker.
- `crates/permission-service/src/tests.rs`: `test_authorization_does_not_cache_decision_read_before_policy_delete`,
  `test_authorization_batch_none_does_not_cache_decision_read_before_policy_delete`,
  `test_authorization_batch_and_does_not_cache_decision_read_before_policy_delete`,
  `test_authorization_batch_or_does_not_cache_decision_read_before_policy_delete`, and
  `test_authorization_view_gate_does_not_cache_decision_read_before_grant_delete`. They lock in where each consumer
  takes its snapshot: a request reads the deciding `permit` (or the `permissions:view` grant) and is held inside the
  policy storage while the policy is deleted through the API; it may return the old decision, but the repeated
  request must see the delete. Moving the capture in `authorize`, `authorize_batch`, or `evaluate_meta_decision` after
  its policy read makes the matching test fail.
- **Open:** no automated test covers the replica guard in the chart. It was verified manually with `helm template`:
  Postgres mode with `replicaCount=3`, or with autoscaling and `maxReplicas=5`, fails unless both notification
  switches are `true` (each switch alone fails); config-file mode with `replicaCount=3` and autoscaling with
  `maxReplicas=1` render without them.

## See also

- `docs/service/docs/policy-evaluation.md`, "Decision Cache Lookup" and "Response and decision caching".
- `docs/service/docs/notifications.md`, "Cross-replica cache invalidation".
- `docs/service/docs/deployment.md`, "Running more than one replica".
- `security/config-file-loading.md` for when config-file replicas pick up a configuration change.
- `security/principal-id-resolution.md` for how the cache key's principal id is chosen.
- [`moka` 0.12.10 `future::Cache` documentation](https://docs.rs/moka/0.12.10/moka/future/struct.Cache.html).

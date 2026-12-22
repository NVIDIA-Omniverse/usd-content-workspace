# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import time as time_module
from time import time

from app.config import settings
from app.lib.models.resource_filter import ResourceFilter
from app.lib.observability.cache_hydration_metrics import cache_hydration_metrics
from app.lib.permissions.storage_permissions import redis_cache
from app.lib.permissions.storage_permissions.cache_scope import CacheScope
from app.lib.permissions.storage_permissions.cache_writer_registry import writer_for_op
from app.lib.permissions.storage_permissions.storage_cache import StorageCache
from app.lib.permissions.storage_permissions.directory_contents import (
    DirectoryContents,
    ListingOutcome,
)

# Imported by name, not called through its module: tests replace
# fetch_from_storage_api on this module, and only a name bound here keeps those
# patches reaching _fetch_dir_contents.
from app.lib.permissions.storage_permissions.storage_api import fetch_from_storage_api

logger = logging.getLogger(__name__)


async def init_cache_for_user(
    scope: CacheScope, filters_used_in_request: list[ResourceFilter]
) -> None:
    """
    For storage events, filters will always have resource_id
    values that represent a folder.
    We need to cache the contents of the folder specified.

    For storage events, the FilterType always is STARTS_WITH_(LAZY or GREEDY),
    so we want to know about events "in" the folder specified by the resource_id.

    We may be re-initializing, so free up memory from any filters that
    were in the cache already but are no longer needed.

    :param scope: The queue and presenting principal this cache is
        namespaced by; `scope.key` is what the Redis keys are built from
    :param filters_used_in_request: List of ResourceFilters objects used in request
    """
    # The first thing to do is to initialize the cache dict, possibly from Redis
    cache_dict = await StorageCache.get_instance(scope)

    if not filters_used_in_request:
        # Reconnect: bulk-hydrate every dir this scope had touched from Redis
        # so a Pod B that didn't see the original consume still inherits Pod
        # A's accumulated resource_paths and previously_visible_paths. On
        # Redis empty/disabled/unreachable the helper returns 0 and the
        # cache stays empty — _fetch_dir_contents will lazily populate.
        # Another principal's state on the same queue lives under a
        # different scope key and is not reachable from here.
        hydrated = await redis_cache.hydrate_all_dirs_from_redis(scope, cache_dict)
        # This branch IS the reconnect path, so the scope's queue name is
        # always a non-durable broker name and always embeds the reconnect
        # token the client just presented. Log the reference, never the
        # name and never the scope key.
        logger.info(
            "reconnect hydrated %d directories from Redis for queue %s",
            hydrated,
            scope.queue_ref,
        )
        return

    filters_used_in_request = set(filters_used_in_request)

    # for each filter, make sure we have results from the storage API cached
    for _filter in set(filters_used_in_request):
        await _fetch_dir_contents(_filter.resource_id)

    # if there are old filters in the cache no longer being used,
    # free up memory by deleting those keys from the cache dict
    keys_still_in_use = {_cache_key(rf.resource_id) for rf in filters_used_in_request}
    keys_to_delete = {key for key in cache_dict if key not in keys_still_in_use}

    # Contractual: this branch does NOT enqueue Redis ops in this Epic
    # — Redis entries TTL out naturally; future readers should not add
    # a Redis cleanup here.
    for key in keys_to_delete:
        # pop with a default rather than del: another task may already
        # have removed the key, which is not an error here.
        removed = cache_dict.pop(key, None)
        if removed is not None:
            # The entry leaves the stream's cache here, so any events
            # dropped against it are reported now or never.
            report_dropped_events(cache_dict.scope, removed)


async def get_parent_resource(resource_address: str) -> DirectoryContents:
    """
    We need to check on the permissions for the folder that this
    resource is in.
    So we need to get the DirectoryContents object for the parent
    of the object at the resource_address.
    """
    folder_path = _parent_folder_path(resource_address)
    return await _fetch_dir_contents(folder_path)


def _cache_key(path: str) -> str:
    return f"storage-permissions:{path}"


async def _fetch_dir_contents(
    resource_address: str,
) -> DirectoryContents:
    """
    Fetches the contents of the directory at `resource_address`,
    either from the cache or from the storage API.
    """
    cache_key = _cache_key(resource_address)
    cache_dict = await StorageCache.get_instance()
    old_dir_contents = cache_dict.get(cache_key)

    if old_dir_contents and not old_dir_contents.expired():
        return old_dir_contents

    # Wall-clock starts here so it covers Redis hydration AND, on miss,
    # the storage-API call plus in-memory install.
    hydrate_start = time_module.monotonic()
    scope = cache_dict.scope

    redis_dir_contents = await redis_cache.hydrate_dir_from_redis(
        scope, resource_address
    )
    if redis_dir_contents is not None:
        if (
            old_dir_contents
            and old_dir_contents.authorized
            and redis_dir_contents.authorized
        ):
            redis_dir_contents.absorb_disappeared_paths(old_dir_contents)

        _install_entry(cache_dict, cache_key, redis_dir_contents)

        elapsed_ms = (time_module.monotonic() - hydrate_start) * 1000.0
        cache_hydration_metrics.record_hydrate("redis", elapsed_ms)
        logger.debug(
            "hydrated dir from redis for queue %s in %.1f ms",
            scope.queue_ref,
            elapsed_ms,
            extra={"queue_ref": scope.queue_ref, "elapsed_ms": elapsed_ms},
        )
        return redis_dir_contents

    new_dir_contents = await fetch_from_storage_api(resource_address)

    if old_dir_contents and old_dir_contents.authorized and new_dir_contents.authorized:
        new_dir_contents.absorb_disappeared_paths(old_dir_contents)

    # An authorized result (a 200 listing or the storage API's empty-listing
    # 404) keeps the full permissions TTL it was built with. For an
    # unauthorized result (a 403, an unsupported-address 400, or any other
    # 404): on the initial check (during initialize()), old_dir_contents is
    # None and the result stays immediately-expired so the first incoming
    # event triggers a fresh Storage API call. On re-checks, the debounce
    # prevents calling the Storage API more than once per
    # unauthorized_recheck_seconds.
    if not new_dir_contents.authorized and old_dir_contents is not None:
        new_dir_contents.expires_at = (
            time() + settings.settings.unauthorized_recheck_seconds
        )

    _install_entry(cache_dict, cache_key, new_dir_contents, from_storage_api_fetch=True)

    # Mirror the freshly fetched DirectoryContents to Redis as a single
    # bulk-replace Op (DEL + SADD + HSET in one pipeline). The cache-hit
    # early return above intentionally does NOT enqueue — we only
    # write-through when we actually fetched from the storage API.
    writer = writer_for_op()
    if writer is not None:
        writer.enqueue(
            redis_cache.replace_dir(
                scope_key=writer.scope_key,
                dir_path=resource_address,
                files=frozenset(new_dir_contents.resource_paths or ()),
                folders=frozenset(new_dir_contents.folders or ()),
                authorized=new_dir_contents.authorized,
                expires_at=new_dir_contents.expires_at,
                prev=dict(new_dir_contents.previously_visible_paths),
            )
        )

    elapsed_ms = (time_module.monotonic() - hydrate_start) * 1000.0
    cache_hydration_metrics.record_hydrate("storage_api", elapsed_ms)
    logger.debug(
        "hydrated dir from storage api for queue %s in %.1f ms",
        scope.queue_ref,
        elapsed_ms,
        extra={"queue_ref": scope.queue_ref, "elapsed_ms": elapsed_ms},
    )

    return new_dir_contents


def _install_entry(
    cache_dict: StorageCache,
    cache_key: str,
    dir_contents: DirectoryContents,
    from_storage_api_fetch: bool = False,
) -> None:
    """
    Install a fetched or hydrated entry under ``cache_key`` and report the
    unreported drops of the entry it replaces, exactly once.

    The replaced entry is read here, at install time, not taken from an
    earlier read: a fetch awaits Redis and the storage API, and while it
    waits another task on the same stream (a gRPC filter update racing the
    consume loop) can install its own entry under the same key and have
    events dropped against it. That entry is the one leaving the cache.
    There is no await between the read, the install, and the report.

    For an unauthorized storage-API fetch, the fetch-time line carries the
    replaced entry's count. Otherwise report_dropped_events does, and emits
    nothing when there is no count to report.
    """
    replaced = cache_dict.get(cache_key)
    cache_dict[cache_key] = dir_contents

    if from_storage_api_fetch and not dir_contents.authorized:
        _log_unauthorized_listing(cache_dict.scope, dir_contents, replaced)
    elif replaced is not None:
        report_dropped_events(cache_dict.scope, replaced)


def _log_unauthorized_listing(
    scope: CacheScope,
    new_dir_contents: DirectoryContents,
    replaced_dir_contents: DirectoryContents | None,
) -> None:
    """
    Record, without DEBUG logging, that a storage-API listing left a
    directory unauthorized for this stream, so its storage events are being
    dropped until the next recheck.

    ``dropped_events`` is the count of unreported events the readers
    dropped against the unauthorized entry this fetch replaced, or 0 when
    there was none. This line is that entry's one report, so
    report_dropped_events is not also called for it (see _install_entry).
    Drops against an entry that leaves the cache any other way are reported
    by report_dropped_events.
    The line carries the queue reference, the storage status, the listing
    outcome and the count in its message text, and the same values as record
    extras. No folder path, token, or queue name, at this or any other level:
    folder paths stay out of telemetry.
    """
    outcome = new_dir_contents.outcome
    dropped_events = (
        0
        if replaced_dir_contents is None
        else _take_dropped_events(replaced_dir_contents)
    )

    extra = _unauthorized_log_extra(scope, outcome, dropped_events)
    fields, values = _unauthorized_log_fields(extra)
    logger.log(
        _unauthorized_log_level(outcome),
        "storage listing did not authorize a directory; "
        f"its storage events are dropped until the recheck ({fields})",
        *values,
        extra=extra,
    )


def report_dropped_events(scope: CacheScope, dir_contents: DirectoryContents) -> None:
    """
    Report the storage events dropped against an unauthorized entry that is
    leaving this stream's cache, unless a fetch-time line already carried
    them (see _log_unauthorized_listing).

    Called wherever an entry leaves the cache other than by an unauthorized
    storage-API refetch: an authorized refetch, Redis hydration, a filter
    update that drops the directory, and stream end. Emits nothing for an
    authorized entry or when no events were dropped. The count is taken from
    the entry, so a second call for the same entry reports nothing and each
    drop is reported once.

    Same level rule, message values and extras as the fetch-time line, and
    for the same reason no folder path, token, or queue name. An entry
    hydrated from Redis has no outcome and is reported at WARNING.
    """
    dropped_events = _take_dropped_events(dir_contents)
    if dropped_events == 0:
        return

    outcome = dir_contents.outcome
    extra = _unauthorized_log_extra(scope, outcome, dropped_events)
    fields, values = _unauthorized_log_fields(extra)
    logger.log(
        _unauthorized_log_level(outcome),
        "storage events were dropped for a directory the storage listing "
        f"did not authorize ({fields})",
        *values,
        extra=extra,
    )


def report_dropped_events_at_stream_end(cache_dict: StorageCache) -> None:
    """
    Report the drops against every unauthorized entry still in a stream's
    cache when the stream ends. The entries are left in place; their counts
    are taken, so a later report for the same entry emits nothing.
    """
    for dir_contents in list(cache_dict.values()):
        report_dropped_events(cache_dict.scope, dir_contents)


def _take_dropped_events(dir_contents: DirectoryContents) -> int:
    """
    Return the count of events dropped against an unauthorized entry and
    reset it to 0, so the same drops are never reported twice. An authorized
    entry has no drops to report and returns 0.
    """
    if dir_contents.authorized:
        return 0
    dropped_events = dir_contents.dropped_events
    dir_contents.dropped_events = 0
    return dropped_events


def _unauthorized_log_level(outcome: ListingOutcome | None) -> int:
    """
    A 403 is an ordinary denial, so it is INFO. An unsupported-address 400
    or an unrecognized 404 points at an address no backend serves, a
    misrouted storage endpoint, or a reworded empty-listing message, so it
    warns. So does an unknown outcome (an entry hydrated from Redis).
    """
    return logging.INFO if outcome is ListingOutcome.FORBIDDEN else logging.WARNING


def _unauthorized_log_extra(
    scope: CacheScope, outcome: ListingOutcome | None, dropped_events: int
) -> dict:
    return {
        "queue_ref": scope.queue_ref,
        "storage_status": None if outcome is None else outcome.storage_status,
        "listing_outcome": None if outcome is None else outcome.value,
        "dropped_events": dropped_events,
    }


def _unauthorized_log_fields(extra: dict) -> tuple[str, tuple]:
    """
    The message-text form of ``extra``: a ``key=%s, ...`` fragment naming
    every key, in the dict's order, and the matching %-arguments.

    Derived from the extras themselves, so a key added there reaches the
    message too. The log formatters write the message and fixed keys only,
    never record extras, so the message is the only place these values
    reach a log sink.
    """
    fields = ", ".join(f"{key}=%s" for key in extra)
    return fields, tuple(extra.values())


def _parent_folder_path(file_path: str) -> str:
    """
    Given a path like a/b/c, a/b/c/, or a/b/file.usd
    this will return the parent folder path:
    a/b/
    """
    return file_path.rstrip("/").rsplit("/", 1)[0] + "/"

# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The CacheWriter registry and the cache-scope binding that mutators use to find one.

The non-durable consumer registers each stream's ``CacheWriter`` here under its
cache-scope key and binds the stream's ``CacheScope`` to a ContextVar. Code that
mutates the auth cache then calls ``writer_for_op()`` to find the writer for the
scope bound in its context; with Redis enabled, an Op that finds none is counted
and logged as a skip. ``CacheWriter`` itself is defined in
``app/lib/permissions/storage_permissions/cache_writer.py``.
"""

from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar, Token
from enum import StrEnum

from app.config import settings
from app.lib.observability.cache_writer_metrics import cache_writer_metrics
from app.lib.permissions.storage_permissions.cache_scope import CacheScope
from app.lib.permissions.storage_permissions.cache_writer import CacheWriter

# Lines moved out of cache_writer keep its logger name, the name operators
# filter the write-through skip lines on.
logger = logging.getLogger("app.lib.permissions.storage_permissions.cache_writer")


# ---------------------------------------------------------------------------
# Context plumbing: per-scope registry + ContextVar
# ---------------------------------------------------------------------------
#
# DirectoryContents mutators run on the auth-check hot path with no direct
# reference to the owning stream's CacheWriter. To enqueue per-mutation Ops
# without changing every mutator's signature, callers (the consumer
# lifecycle) bind the active CacheScope to a ContextVar before mutations run,
# and mutators call ``writer_for_op()`` to look up the writer via the
# module-level registry.
#
# The registry is keyed on a CacheScope's ``key`` -- the queue name plus the
# presenting principal's reference -- so a second principal attaching to the
# same non-durable queue registers its OWN writer instead of displacing the
# first's. The ContextVar holds the CacheScope object itself, not its key:
# lookups read ``.key``, and the only value ever written down is
# ``.queue_ref``. The functions below keep the ``queue_id`` spelling in their
# names for now; the value they carry is a cache scope.
#
# Contracts:
#   - ``register_writer`` is defensive: a second registration for the same
#     scope key drains-and-stops the prior writer to avoid leaking its
#     drainer task.
#   - ``writer_for_op()`` NEVER raises. It returns ``None`` when
#     ``settings.redis_enabled`` is False, when the ContextVar is unset, or
#     when no writer is registered for the bound scope's key.
#   - ``writer_for_op()`` is called exactly once per Op, immediately before
#     that Op is enqueued -- the name says so. With Redis enabled, a ``None``
#     from it therefore IS one skipped Op, and it counts that skip in
#     ``cache_writer.skips`` (see :class:`SkipReason`) and logs it. With
#     Redis disabled it records nothing. It is not a check: calling it only
#     to ask whether a writer exists counts a skip that never happened.


class SkipReason(StrEnum):
    """
    Why ``writer_for_op()`` found no CacheWriter for a write-through Op while
    Redis was enabled.

    ``UNBOUND`` means no CacheScope was bound in the calling context: a
    mutation ran outside a stream that bound one, or a bind failed to
    propagate across a task or context boundary. It is always a service
    defect. ``UNREGISTERED`` means a scope was bound but no writer is
    registered under its key. A cleanup racing the stream's last mutations
    produces it sporadically; that is expected and not worth alerting on,
    though the skipped Op still never reaches Redis. A sustained rate on one
    stream is a defect.

    The values are the exported ``reason`` attribute of ``cache_writer.skips``
    and the ``reason`` value of the skip's log line.
    """

    UNBOUND = "unbound"
    UNREGISTERED = "unregistered"


_writer_registry: dict[str, CacheWriter] = {}

# Anchors drain-and-stop tasks scheduled by `register_writer` for replaced
# writers. Without a strong reference, the event loop may drop the task
# (engineering best-practices §`asyncio.create_task` orphan rule). Tasks
# discard themselves on completion via add_done_callback so the set stays
# bounded by the number of in-flight replace-drains (typically zero).
_pending_drain_tasks: set[asyncio.Task] = set()

# The CacheScope bound to the current context. It holds the scope rather
# than its key so that ``writer_for_op()`` can name an unregistered skip's
# stream through ``.queue_ref``: the key embeds the reconnect token and is
# used only to look the writer up.
_active_queue_id_var: ContextVar[CacheScope | None] = ContextVar(
    "cache_writer_active_queue_id", default=None
)

# Set by the first ``unbound`` skip in this process, so that skip alone logs
# at WARNING and every later one at DEBUG. A plain flag suffices: no await
# separates its read from its write, so no other coroutine can observe it
# half-updated. Process lifetime; nothing clears it. Tests reset it
# with ``mocker.patch.object(cache_writer_registry, "_unbound_skip_warned",
# False)``.
_unbound_skip_warned = False


def register_writer(writer: CacheWriter) -> None:
    """
    Register ``writer`` under its own cache-scope key.

    Takes the writer rather than a key and a writer because the registry
    is keyed on the writer's cache-scope key, so the key is the writer's
    to supply: passing both makes a key/writer mismatch representable, and
    a mismatched pair would register a writer where no lookup can reach it
    while shadowing the one that belongs there. The call site already
    holds the writer, so passing it alone costs nothing there, and it is
    symmetric with :func:`unregister_writer`.

    If a writer is already registered for this scope key, drain-and-stop
    the prior writer (best-effort, bounded) and replace it. This handles
    the corner case where a consumer's cleanup path raced ahead of a
    reconnect attempt — the old drainer task would otherwise leak. A
    re-attach by the same principal reaches that replacement, and so does a
    second CONCURRENT client of that principal sharing its token on this
    pod: both resolve to one scope key. A different principal on the same
    queue has a different scope key and registers alongside.

    For two concurrent same-principal streams that is a live limitation: the
    second registration drains and stops the first stream's writer, the
    surviving first stream's mutators then enqueue onto the successor's
    writer, and if the successor ends first the survivor's write-through is
    lost: each of the survivor's later Ops is counted as an
    ``unregistered`` skip in ``cache_writer.skips`` and goes no further
    (redesign filed on b.uze).

    The registry is keyed on the raw scope key (which embeds a non-durable
    broker name, and so the stream's reconnect token) because lookups must
    match the ``key`` of the scope mutators bind to the ContextVar. That
    value is never written down: the task name and the log line below both
    use the writer's redacted ``queue_ref`` instead.
    """
    scope_key = writer.scope_key
    existing = _writer_registry.get(scope_key)
    if existing is not None and existing is not writer:
        queue_ref = writer.queue_ref
        # Bound before the call so the failure path below can dispose of
        # it: the coroutine object exists as soon as the argument is
        # evaluated, i.e. before `create_task` runs.
        coro = existing.drain_and_stop(timeout=1.0)
        try:
            task = asyncio.create_task(
                coro, name=f"cache-writer-replace-drain:{queue_ref}"
            )
        except RuntimeError:
            # No running loop. Close the coroutine that will now never be
            # scheduled, else it warns "was never awaited" at GC time.
            coro.close()
            # Nothing we can do here; the prior writer is orphaned but the
            # new one supersedes it in the registry.
            logger.warning(
                "register_writer could not schedule drain of replaced "
                "writer (queue=%s): no running event loop",
                queue_ref,
            )
        else:
            # Anchor the task so the loop doesn't GC it mid-drain; the
            # callback removes it on completion to keep the set bounded.
            _pending_drain_tasks.add(task)
            task.add_done_callback(_pending_drain_tasks.discard)
    _writer_registry[scope_key] = writer


def unregister_writer(writer: CacheWriter) -> None:
    """
    Remove ``writer``'s registry entry, if ``writer`` still owns it.

    Takes the writer rather than a scope key because the entry belongs to
    a writer and not to the key. A same-scope re-attach replaces the entry
    (see :func:`register_writer`), and the replaced writer's own cleanup
    path runs afterwards; popping by key there would remove the LIVE
    successor, after which ``writer_for_op()`` returns ``None`` in the
    successor's context and its write-through is lost, each Op surfacing
    only as an ``unregistered`` skip in ``cache_writer.skips``. Both call
    sites already hold the writer object, so passing it costs nothing at
    the call site and makes a key/writer mismatch unrepresentable.

    Idempotent — a missing entry, or an entry owned by a successor writer,
    is left alone.
    """
    scope_key = writer.scope_key
    if _writer_registry.get(scope_key) is writer:
        del _writer_registry[scope_key]


def get_writer_for_queue(queue_id: str) -> CacheWriter | None:
    """
    Return the registered writer for the cache-scope key ``queue_id``, or
    ``None``.
    """
    return _writer_registry.get(queue_id)


def set_active_queue_id(scope: CacheScope) -> Token:
    """
    Bind ``scope`` to the current async context and return a Token so the
    caller can restore the prior value via ``reset_active_queue_id``.

    Binds the scope object, not its key: ``writer_for_op()`` looks the
    writer up by ``scope.key`` and, when none is registered, names the
    stream by ``scope.queue_ref`` -- the only part of a scope that is ever
    written down.
    """
    return _active_queue_id_var.set(scope)


def reset_active_queue_id(token: Token) -> None:
    """Restore the prior ContextVar value captured by ``set_active_queue_id``."""
    _active_queue_id_var.reset(token)


def writer_for_op() -> CacheWriter | None:
    """
    Return the CacheWriter for the cache scope bound to the current context,
    or ``None`` if any of the following holds:

    - ``settings.redis_enabled`` is False (no write-through configured).
      Nothing is recorded.
    - No scope is bound in this context. Counted as a
      :attr:`SkipReason.UNBOUND` skip.
    - No writer is registered for the bound scope's key. Counted as a
      :attr:`SkipReason.UNREGISTERED` skip, naming the stream by the
      scope's ``queue_ref``.

    Call it exactly once per Op, immediately before enqueueing that Op,
    and skip the enqueue when it returns ``None``. With Redis enabled each
    ``None`` is one skipped Op: it increments ``cache_writer.skips`` once
    and logs one line, so calling it any other way -- as a check whether a
    writer exists, or twice for one Op -- miscounts.

    Never raises.
    """
    if not settings.settings.redis_enabled:
        return None
    scope = _active_queue_id_var.get()
    if scope is None:
        _record_skip(SkipReason.UNBOUND, queue_ref=None)
        return None
    writer = _writer_registry.get(scope.key)
    if writer is None:
        _record_skip(SkipReason.UNREGISTERED, queue_ref=scope.queue_ref)
    return writer


def _record_skip(reason: SkipReason, queue_ref: str | None) -> None:
    """
    Count and log one write-through Op that ``writer_for_op()`` found no
    writer for.

    ``queue_ref`` is the bound scope's redacted reference, or ``None`` for an
    ``unbound`` skip, which has no scope to name; the log line then carries
    no ``queue_ref`` at all. This never sees the scope key, so it cannot
    write one down. The reason and the reference are in the message text as
    well as the record extras, because the log formatters write no extras.

    The first ``unbound`` skip in the process logs at WARNING, because an
    unbound mutation is always a service defect; every other skip logs at
    DEBUG and is visible through the counter.
    """
    global _unbound_skip_warned

    cache_writer_metrics.record_skip(reason.value, queue_ref)

    extra: dict[str, str] = {"reason": reason.value}
    values = f"reason={reason.value}"
    if queue_ref is not None:
        extra["queue_ref"] = queue_ref
        values += f", queue_ref={queue_ref}"
    if reason is SkipReason.UNBOUND and not _unbound_skip_warned:
        _unbound_skip_warned = True
        logger.warning(
            "write-through op skipped: no CacheScope is bound in this context, "
            "so the auth-cache mutation was not written to Redis. This is a "
            "service defect; please report it. Later occurrences log at DEBUG "
            "and are counted in cache_writer.skips{reason=unbound}. (%s)",
            values,
            extra=extra,
        )
        return
    logger.debug(
        "write-through op skipped: no active CacheWriter (%s)", values, extra=extra
    )

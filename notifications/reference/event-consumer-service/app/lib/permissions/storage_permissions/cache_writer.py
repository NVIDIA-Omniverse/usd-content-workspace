# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from notification_common.redis import redis_client
from notification_common.observability import safe_exceptions

from app.config import settings
from app.lib.observability.cache_writer_metrics import cache_writer_metrics
from app.lib.permissions.storage_permissions.cache_scope import CacheScope

logger = logging.getLogger(__name__)

# Hardcoded per the SDD: only the buffer cap is operator-tunable.
# Debounce window and per-batch op cap are fixed.
_DEBOUNCE_SECONDS = 0.050  # 50 ms
_BATCH_OP_CAP = 100

# When Redis is unreachable for an extended window the drainer can fail
# every iteration. To avoid log flooding, a flush failure is logged only on
# the first consecutive failure and on every this-many-th one after it. The
# failures in between are recorded nowhere: flush failures are not metered.
_REDIS_FAILURE_LOG_INTERVAL = 50


class CacheWriter:
    """
    Per-scope write-through batcher for auth-cache mutations.

    One writer per (queue, presenting principal) pair -- see
    :class:`~app.lib.permissions.storage_permissions.cache_scope.CacheScope`.
    Two principals attached to the same non-durable queue therefore each get
    their own writer and their own Redis namespace; two streams from the
    same principal share one, as they always have.

    The hot auth-check path calls the synchronous :meth:`enqueue` to push
    an Op onto an :class:`asyncio.Queue`. A long-lived background drainer
    task batches Ops with a debounce-or-cap policy and flushes them to
    Redis via a single pipelined call per batch.

    Lifecycle:
        - ``__init__`` creates the buffer; it does NOT start the drainer.
        - ``start()`` creates and stores the drainer task. Callers must
          call ``start()`` before any mutations enqueue Ops.
        - ``drain_and_stop(timeout)`` flushes pending Ops within the
          timeout, then cancels the drainer. Every exit from it -- drained,
          timed out, no running drainer, or the stop itself cancelled --
          runs one stop tail: no drainer is left running, the Ops still
          held are counted as abandoned, and the writer's
          ``cache_writer.queue_depth`` contribution returns to zero.
          Idempotent.

    Failure model:
        - ``enqueue`` never raises. On overflow the OLDEST Op is dropped
          and ``cache_writer.drops`` is incremented.
        - The drainer never raises out of its loop. Redis exceptions are
          logged (rate-limited); the loop continues. Any other exception
          is logged and ends the drainer; the Ops it leaves behind are
          counted when the writer stops.
        - Ops still buffered, or in a batch whose Redis write had not
          returned, when the writer stops are discarded: they are counted
          in ``cache_writer.abandoned`` and logged once per stop.
    """

    def __init__(self, scope: CacheScope) -> None:
        # These writers exist only for non-durable queues, so the scope's
        # queue name carries the stream's reconnect token. The scope key is
        # what the Redis keys are built from and must stay exact, but
        # nothing observable may repeat it: every log line, task name, and
        # metric attribute below uses this reference instead. It is the bare
        # `sha256-...` form, identical to the `queue_ref` the same stream's
        # spans carry, so a metric series joins its trace by exact match.
        # It is queue-only, so the two writers of one queue's two principals
        # report under the same reference -- deliberately; the depth
        # baseline, which no two writers may share, lives on each writer
        # (`_last_reported_depth` below).
        self._queue_ref = scope.queue_ref
        self._buffer: asyncio.Queue[Any] = asyncio.Queue(
            maxsize=settings.settings.cache_writer_buffer_cap
        )
        # Public read-only handle so callers (DirectoryContents mutators)
        # can build Ops without reaching into private state.
        self.scope_key = scope.key
        self._drainer_task: asyncio.Task | None = None
        self._stopped = False
        self._current_pipeline_task: asyncio.Task | None = None
        self._consecutive_redis_failures = 0
        # The number of Ops the drainer has taken from the buffer whose
        # flush has not yet returned (written, or failed and logged). It
        # closes the shutdown race where the buffer is empty AND no
        # pipeline task exists yet, but the drainer holds Ops in a local
        # batch. It is deliberately NOT cleared when the drainer is
        # cancelled or crashes: those Ops were never confirmed written, and
        # the stop tail counts them as abandoned.
        self._held_ops = 0
        # The depth this writer last reported to `cache_writer.queue_depth`.
        # That series sums every writer of one queue, so each writer
        # reports only the change from its own last sample; see
        # `_report_depth`.
        self._last_reported_depth = 0

    @property
    def queue_ref(self) -> str:
        """
        The reference to this writer's queue that is safe to write down.

        Public because the writer's lifecycle is driven from outside it --
        the non-durable consumer and ``register_writer`` both log about a
        writer they hold -- and those lines must name the same stream the
        same way this class's own lines do.
        """
        return self._queue_ref

    def start(self) -> None:
        """
        Create and store the long-lived drainer task. Idempotent — a
        second call is a no-op.

        If Redis is not configured (``redis_client.redis_client is None``)
        the drainer is NOT created. Subsequent ``enqueue`` calls fill the
        buffer to its cap and then drop-oldest fires from ``enqueue`` —
        keeping drop accounting at the buffer boundary instead of
        silently losing batches downstream. The Ops still buffered when
        the writer stops are counted in ``cache_writer.abandoned``.
        """
        if self._drainer_task is not None:
            return
        if redis_client.redis_client is None:
            logger.info(
                "CacheWriter drainer not started: Redis is not configured "
                "(queue=%s). Ops will accumulate in the buffer until "
                "the cap is reached, then drop-oldest fires.",
                self._queue_ref,
            )
            return
        self._drainer_task = asyncio.create_task(
            self._drain_loop(), name=f"cache-writer-drainer:{self._queue_ref}"
        )

    def enqueue(self, op: Any) -> None:
        """
        Push an Op onto the buffer.

        Synchronous from the caller's perspective; never awaits and
        never raises. On overflow the OLDEST queued Op is dropped (popped
        from the front) and ``cache_writer.drops`` is incremented.
        """
        try:
            self._buffer.put_nowait(op)
        except asyncio.QueueFull:
            try:
                self._buffer.get_nowait()
            except asyncio.QueueEmpty:
                # Cap is 0 or another consumer drained it between the
                # put_nowait failure and now. Either way, dropping this
                # op is the correct outcome.
                pass
            try:
                self._buffer.put_nowait(op)
            except asyncio.QueueFull:
                # Defensive: another producer raced us. The new op is
                # dropped instead of an older one; still record the drop.
                pass
            cache_writer_metrics.record_drop(self._queue_ref)

    async def drain_and_stop(self, timeout: float) -> None:
        """
        Flush any pending Ops then stop the drainer task.

        Bounded — returns within ``timeout`` even if Redis hangs. Cancels
        any in-flight pipeline if the timeout fires. Idempotent: calling
        twice after the writer has stopped does not raise.

        Every exit -- drained, timed out, no running drainer, or this call
        itself cancelled -- runs the same synchronous stop tail: a drainer
        still running is cancelled, the Ops still held are counted in
        ``cache_writer.abandoned`` and logged, and this writer's depth
        contribution is returned to zero. No depth sample follows the
        tail. In the deployed service "no running drainer" means the
        drainer crashed. A drainer that was never started -- ``start()``
        found no Redis client -- is reachable only in tests: settings
        validation refuses ``redis_enabled`` without ``redis_uri``, and
        the client is built from that same setting.

        A ``CancelledError`` leaves this call only when this call itself
        was cancelled, and only after the tail has run; the drainer's own
        cancellation never propagates. Nothing else is raised. A caller
        already unwinding a cancellation of its own when it calls this
        gets a normal return, so its cleanup can finish.
        """
        if self._stopped:
            return
        self._stopped = True

        task = self._drainer_task
        timed_out = False
        try:
            if task is not None and not task.done():
                try:
                    await asyncio.wait_for(self._wait_for_empty(task), timeout=timeout)
                except asyncio.TimeoutError:
                    timed_out = True
                    # Force-cancel an in-flight pipeline so the drainer can
                    # exit.
                    in_flight = self._current_pipeline_task
                    if in_flight is not None and not in_flight.done():
                        in_flight.cancel()

                task.cancel()
                # `asyncio.wait`, not `await task`: it never raises the
                # drainer's outcome, so a CancelledError out of it is this
                # call's own. Awaiting the task instead would raise the
                # drainer's cancellation here, indistinguishable from this
                # call's, and a cancel of this call would be forwarded to the
                # drainer rather than kept pending on this call -- lost
                # outright if the drainer finished without raising it.
                await asyncio.wait({task})
                drainer_error = None if task.cancelled() else task.exception()
                if drainer_error is not None:
                    safe_exceptions.log_exception(
                        logger,
                        logging.ERROR,
                        "CacheWriter drainer raised on shutdown (queue=%s)",
                        self._queue_ref,
                        exc=drainer_error,
                    )
        finally:
            # Synchronous: no await, so nothing interleaves with the tail.
            # The drainer can still be running here only when this call was
            # itself cancelled while waiting. Once cancelled it raises at
            # its current await, and every depth sample in the drain loop
            # sits after one, so it reports no depth after the zero below.
            # Nor does it touch `_held_ops` on the way out, so the count
            # below is exact: an Op whose `buffer.get()` was cancelled
            # stays in the buffer.
            if task is not None and not task.done():
                task.cancel()
            self._drainer_task = None
            abandoned = self._buffer.qsize() + self._held_ops
            if abandoned > 0:
                _record_abandoned(self._queue_ref, abandoned, timed_out)
            self._report_depth(0)

    def _report_depth(self, depth: int) -> None:
        """
        Report ``depth`` to ``cache_writer.queue_depth`` as the change from
        this writer's own last report, and remember it as that report.

        The series sums every writer of one queue, so the baseline is this
        writer's alone: a writer never subtracts another writer's
        contribution, and its final zero on stop removes exactly what it
        added.
        """
        cache_writer_metrics.record_queue_depth(
            self._queue_ref, depth=depth, previous=self._last_reported_depth
        )
        self._last_reported_depth = depth

    async def _wait_for_empty(self, task: asyncio.Task) -> None:
        """
        Poll until the buffer is empty AND no pipeline is in flight AND
        the drainer holds no Ops -- or until the drainer ``task`` has
        ended.

        ``_held_ops`` covers the window between the drainer's first
        ``buffer.get()`` and the return of the corresponding flush --
        without it, ``drain_and_stop`` can return mid-batch and the
        in-hand Ops are dropped on shutdown.

        A drainer that has already ended (it crashed) will never empty
        the buffer, so waiting longer cannot help: returning on
        ``task.done()`` ends the stop at once instead of spending the
        whole timeout and reporting the stop as a timed-out drain.
        """
        while not task.done():
            in_flight = self._current_pipeline_task
            pipeline_done = in_flight is None or in_flight.done()
            if self._buffer.empty() and pipeline_done and self._held_ops == 0:
                return
            await asyncio.sleep(0.005)

    async def _drain_loop(self) -> None:
        """
        Long-lived drainer. Waits for the first Op, batches more under a
        debounce-or-cap policy, then flushes the batch via a single
        Redis pipeline per iteration.

        ``_held_ops`` tracks the batch as it grows and is cleared only once
        ``_flush`` returns. A cancellation or crash leaves it set, so the
        stop tail counts those Ops as abandoned.
        """
        try:
            while True:
                first = await self._buffer.get()
                batch = [first]
                self._held_ops = len(batch)
                deadline = time.monotonic() + _DEBOUNCE_SECONDS

                while len(batch) < _BATCH_OP_CAP:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        op = await asyncio.wait_for(
                            self._buffer.get(), timeout=remaining
                        )
                    except asyncio.TimeoutError:
                        break
                    batch.append(op)
                    self._held_ops = len(batch)

                self._report_depth(self._buffer.qsize())

                await self._flush(batch)
                self._held_ops = 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The loop must never raise upward. A bug here would silently
            # stop the drainer; loud-log it.
            safe_exceptions.log_exception(
                logger,
                logging.ERROR,
                "CacheWriter drainer crashed unexpectedly "
                "(queue=%s); drainer is exiting",
                self._queue_ref,
                exc=exc,
            )

    async def _flush(self, batch: list[Any]) -> None:
        """
        Stage every Op onto a single Redis pipeline and execute.

        Failures are logged (rate-limited) and never raised. The in-flight
        pipeline coroutine is tracked as a task so ``drain_and_stop`` can
        cancel it if the shutdown timeout fires.

        ``start()`` refuses to spawn the drainer when ``redis_client`` is
        None, so this method is only reached when a real client exists.
        """
        start = time.monotonic()
        pipeline = redis_client.redis_client.pipeline()
        for op in batch:
            try:
                # NOTE: relies on Epic 1's Op contract that ``apply_to``
                # is all-or-nothing on staging. If a future Op violates
                # this, the partial commands staged before the raise
                # will still execute below.
                op.apply_to(pipeline)
            except Exception as exc:
                safe_exceptions.log_exception(
                    logger,
                    logging.ERROR,
                    "CacheWriter Op.apply_to raised (queue=%s); skipping op",
                    self._queue_ref,
                    exc=exc,
                )

        execute_task = asyncio.create_task(pipeline.execute())
        self._current_pipeline_task = execute_task
        try:
            await execute_task
            latency_ms = (time.monotonic() - start) * 1000.0
            cache_writer_metrics.record_flush(self._queue_ref, len(batch), latency_ms)
            self._consecutive_redis_failures = 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._consecutive_redis_failures += 1
            should_log = (
                self._consecutive_redis_failures == 1
                or self._consecutive_redis_failures % _REDIS_FAILURE_LOG_INTERVAL == 0
            )
            if should_log:
                safe_exceptions.log_exception(
                    logger,
                    logging.ERROR,
                    "CacheWriter Redis flush failed "
                    "(queue=%s, consecutive_failures=%d, batch_size=%d)",
                    self._queue_ref,
                    self._consecutive_redis_failures,
                    len(batch),
                    exc=exc,
                )
        finally:
            self._current_pipeline_task = None


# Set by the first stop in this process that abandons Ops because its drain
# timed out waiting on Redis, so that stop alone logs at WARNING and every
# later one at DEBUG. Abandoning stops for any other reason log at DEBUG and
# never set it, so they cannot spend the one WARNING a Redis stall gets. All
# are counted in ``cache_writer.abandoned``. A plain flag suffices: no await
# separates its read from its write. Process lifetime; nothing clears it.
# Tests reset it with ``mocker.patch.object(cache_writer_module,
# "_abandoned_warned", False)``.
_abandoned_warned = False


def _record_abandoned(queue_ref: str, count: int, drain_timed_out: bool) -> None:
    """
    Count and log the Ops a stopping writer still held.

    ``count`` is the Ops still buffered plus those in a batch whose Redis
    write had not returned; the caller passes only a positive count.
    ``drain_timed_out`` is True only when the stop gave up waiting on the
    drain. Otherwise the Ops were left because no drainer was running,
    because the stop itself was cancelled, or because they were enqueued
    after the drain had finished. In the deployed service no drainer is
    running only when it crashed; a drainer that was never started (no
    Redis client) is reachable only in tests, because settings validation
    refuses ``redis_enabled`` without ``redis_uri`` and the client is built
    from that same setting.

    The values go into the message arguments as well as ``extra``, because
    pod stdout shows only the message. Only ``queue_ref`` is written down,
    never the scope key or the queue name. The first stop in the process
    whose drain timed out logs at WARNING, because that is a Redis stall an
    operator can act on. Every later timed-out stop, and every abandoning
    stop whose drain did not time out, logs at DEBUG; the latter never
    spend the WARNING. Every abandoning stop is counted.
    """
    global _abandoned_warned

    cache_writer_metrics.record_abandoned(queue_ref, count)

    extra = {
        "queue_ref": queue_ref,
        "abandoned_ops": count,
        "drain_timed_out": drain_timed_out,
    }
    if drain_timed_out and not _abandoned_warned:
        _abandoned_warned = True
        logger.warning(
            "CacheWriter stopped with auth-cache Ops not confirmed written to "
            "Redis (queue=%s, ops=%d, drain_timed_out=%s). The drain timed out "
            "waiting on Redis, which was too slow or unreachable to write them "
            "within the stop timeout. A reconnect can hydrate state missing "
            "these changes until TTL expiry or a refetch; check Redis. Later "
            "occurrences log at DEBUG and are counted in cache_writer.abandoned.",
            queue_ref,
            count,
            drain_timed_out,
            extra=extra,
        )
        return
    logger.debug(
        "CacheWriter stopped with auth-cache Ops not confirmed written to "
        "Redis (queue=%s, ops=%d, drain_timed_out=%s)",
        queue_ref,
        count,
        drain_timed_out,
        extra=extra,
    )

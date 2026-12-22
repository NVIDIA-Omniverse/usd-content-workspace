# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from opentelemetry import metrics
from opentelemetry.metrics import Counter, Histogram, UpDownCounter

from notification_common.config.common_settings import common_settings
from notification_common.config.metadata import project_name


class CacheWriterMetrics:
    """
    Metrics for the auth-cache write-through batcher.

    There is one module-level singleton; each writer identifies itself
    via the ``queue_ref`` argument so OTel attribute aggregation produces
    one independent time-series per queue.

    That argument is a REFERENCE to the queue, not its id. These writers
    exist only for non-durable queues, whose id is the stream's reconnect
    token -- not a credential, but the queue's identifier, so an authorized
    principal that obtains it could attach to the same stream and take a share
    of its events; it is kept out of telemetry as defense in depth -- so the
    caller redacts it (see ``app.lib.queue_names.queue_ref_for_name``) before
    it becomes an exported attribute. The reference is stable, so the
    time-series is still one series per queue.

    It is also the bare ``sha256-<12 hex>`` reference, byte-identical to
    the ``queue_ref`` span attribute the same stream carries, so a series
    here joins that trace by exact match rather than by substring.

    One queue can have more than one live writer at a time: the cache is
    namespaced by queue AND presenting principal, so two principals attached
    to one non-durable queue run one writer each, and a principal's
    replacement writer is registered before the writer it replaced has
    finished draining. They deliberately report under the SAME
    ``queue_ref`` -- a principal component in an exported attribute would
    break that exact-match join, and answers no operator question. Their
    ``cache_writer.queue_depth`` samples therefore sum into one series, which
    stays correct only because each writer reports a change against its OWN
    last-reported depth: ``record_queue_depth`` takes that previous value
    from the writer and keeps no state of its own, so one writer's sample
    never subtracts another's contribution. Each writer returns its
    contribution to zero when it stops.

    ``cache_writer.abandoned`` counts the Ops a writer still held when it
    stopped -- buffered, or in a batch whose Redis write had not returned --
    and so never confirmed written. It carries ``queue_ref`` only, one series
    per queue like ``cache_writer.drops``; the writer's stop log line carries
    whether the drain timed out.

    ``cache_writer.skips`` differs from the series above in one respect: it
    counts Ops that found NO writer, so no writer reports it. It carries a
    ``reason`` attribute (``unbound`` or ``unregistered``), and carries
    ``queue_ref`` only when a scope was bound -- the ``unregistered`` case,
    where the bound scope's own ``queue_ref`` names the stream. An
    ``unbound`` skip has no stream to name and exports no ``queue_ref``.
    Like the rest of the family it sums across the principals of one queue.
    """

    def __init__(self):
        if not common_settings.metrics_enabled:
            return

        self.meter = metrics.get_meter_provider().get_meter(project_name())

        # queue_depth is gauge-shaped (current asyncio.Queue size,
        # sampled by each writer's drainer and returned to zero when the
        # writer stops). UpDownCounter is used
        # here rather than an observable gauge to match the codebase
        # convention (see SseMetrics.active_connections) and because
        # we already have a natural sampling site inside the drainer
        # loop — a callback-driven observable gauge would require us
        # to expose a registry of live writers to a periodic poller.
        # Tradeoff: an UpDownCounter only accepts deltas, so
        # `record_queue_depth` converts each absolute sample into a delta
        # against the value that writer last reported. The writer holds
        # that previous value and passes it in, so this class keeps no
        # per-writer state: several writers can report under one
        # queue_ref at once (two principals of one queue, or a replaced
        # writer still draining beside its successor), and a baseline
        # shared by any two of them would make one's sample cancel the
        # other's.
        self.queue_depth: UpDownCounter = self.meter.create_up_down_counter(
            "cache_writer.queue_depth",
            unit="{op}",
            description="Current number of Ops buffered in the CacheWriter",
        )

        self.flush_latency: Histogram = self.meter.create_histogram(
            "cache_writer.flush_latency",
            unit="ms",
            description="Wall-time per CacheWriter flush",
        )

        self.flush_ops: Counter = self.meter.create_counter(
            "cache_writer.flush_ops",
            unit="{op}",
            description="Number of Ops successfully flushed by the CacheWriter",
        )

        self.drops: Counter = self.meter.create_counter(
            "cache_writer.drops",
            unit="{op}",
            description="Number of Ops dropped on CacheWriter buffer overflow",
        )

        self.skips: Counter = self.meter.create_counter(
            "cache_writer.skips",
            unit="{op}",
            description=(
                "Number of write-through Ops never enqueued because no active "
                "CacheWriter was found"
            ),
        )

        self.abandoned: Counter = self.meter.create_counter(
            "cache_writer.abandoned",
            unit="{op}",
            description=(
                "Number of Ops a CacheWriter still held when it stopped, never "
                "confirmed written to Redis"
            ),
        )

    def record_flush(self, queue_ref: str, ops_count: int, latency_ms: float) -> None:
        if not common_settings.metrics_enabled:
            return

        attrs = {"queue_ref": queue_ref}
        self.flush_ops.add(ops_count, attrs)
        self.flush_latency.record(latency_ms, attrs)

    def record_drop(self, queue_ref: str, count: int = 1) -> None:
        if not common_settings.metrics_enabled:
            return

        self.drops.add(count, {"queue_ref": queue_ref})

    def record_skip(self, reason: str, queue_ref: str | None = None) -> None:
        """
        Count one write-through Op that found no active writer.

        :param reason: Why no writer was found -- the value of a
            ``cache_writer_registry.SkipReason``.
        :param queue_ref: The bound scope's redacted reference, or ``None``
            when no scope was bound. The ``queue_ref`` attribute is omitted
            entirely in that case rather than exported empty.
        """
        if not common_settings.metrics_enabled:
            return

        attrs = {"reason": reason}
        if queue_ref is not None:
            attrs["queue_ref"] = queue_ref
        self.skips.add(1, attrs)

    def record_abandoned(self, queue_ref: str, count: int) -> None:
        """
        Count the Ops a writer still held when it stopped.

        :param queue_ref: The stopping writer's redacted reference.
        :param count: Ops still buffered plus Ops in a batch whose Redis
            write had not returned. The caller records only a positive
            count, so a clean stop exports no series.
        """
        if not common_settings.metrics_enabled:
            return

        self.abandoned.add(count, {"queue_ref": queue_ref})

    def record_queue_depth(self, queue_ref: str, *, depth: int, previous: int) -> None:
        """
        Report a writer's current buffer depth as the change from the depth
        that same writer last reported.

        Stateless: the writer owns its previous value, so writers sharing a
        ``queue_ref`` never share a baseline (see the class docstring). No
        change is exported when ``depth`` equals ``previous``, so a writer
        that never reported a non-zero depth leaves the series untouched
        when it reports zero on stop.

        :param queue_ref: The exported attribute; one series per queue.
        :param depth: The writer's current buffer depth.
        :param previous: The depth this writer last reported, or 0 if it has
            not reported yet.
        """
        if not common_settings.metrics_enabled:
            return

        delta = depth - previous
        if delta != 0:
            self.queue_depth.add(delta, {"queue_ref": queue_ref})


cache_writer_metrics = CacheWriterMetrics()

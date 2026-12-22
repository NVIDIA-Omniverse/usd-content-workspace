# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import MagicMock

import pytest

from app.lib.observability import cache_writer_metrics as cache_writer_metrics_module
from app.lib.observability.cache_writer_metrics import (
    CacheWriterMetrics,
    cache_writer_metrics,
)

# What a CacheWriter actually passes: the BARE `sha256-<12 hex>` reference
# for a non-durable queue. Not the queue's id -- that is the stream's
# reconnect token -- and not the reference wrapped back into a broker-name
# shape, because this exact spelling is what the same stream's spans carry
# as `queue_ref`, and an exported series joins its trace by exact match.
QUEUE_REF = "sha256-0123456789ab"


@pytest.fixture
def mock_queue_depth():
    return MagicMock()


@pytest.fixture
def mock_flush_latency():
    return MagicMock()


@pytest.fixture
def mock_flush_ops():
    return MagicMock()


@pytest.fixture
def mock_drops():
    return MagicMock()


@pytest.fixture
def mock_skips():
    return MagicMock()


@pytest.fixture
def mock_abandoned():
    return MagicMock()


@pytest.fixture(autouse=True)
def setup_mock_meter(
    mock_meter,
    mock_queue_depth,
    mock_flush_latency,
    mock_flush_ops,
    mock_drops,
    mock_skips,
    mock_abandoned,
):
    mock_meter.create_up_down_counter.return_value = mock_queue_depth
    mock_meter.create_histogram.return_value = mock_flush_latency
    # In creation order: CacheWriterMetrics.__init__ creates its counters
    # one after another, and each takes the next mock.
    mock_meter.create_counter.side_effect = [
        mock_flush_ops,
        mock_drops,
        mock_skips,
        mock_abandoned,
    ]


def _named_call(calls, name):
    """
    Find a call from a list of mock call_args_list entries whose first
    positional argument equals ``name``, or whose ``name`` kwarg equals
    ``name``. Used to look up an instrument by its OTel metric name.
    """
    return next(
        c
        for c in calls
        if (c.args and c.args[0] == name) or c.kwargs.get("name") == name
    )


@pytest.fixture
def metrics():
    return CacheWriterMetrics()


class TestInstrumentNames:

    def test_creates_queue_depth_up_down_counter_with_correct_name(self, mock_meter):
        CacheWriterMetrics()

        assert _named_call(
            mock_meter.create_up_down_counter.call_args_list,
            "cache_writer.queue_depth",
        )

    def test_creates_flush_latency_histogram_with_correct_name(self, mock_meter):
        CacheWriterMetrics()

        assert _named_call(
            mock_meter.create_histogram.call_args_list,
            "cache_writer.flush_latency",
        )

    def test_creates_flush_ops_counter_with_correct_name(self, mock_meter):
        CacheWriterMetrics()

        assert _named_call(
            mock_meter.create_counter.call_args_list, "cache_writer.flush_ops"
        )

    def test_creates_drops_counter_with_correct_name(self, mock_meter):
        CacheWriterMetrics()

        assert _named_call(
            mock_meter.create_counter.call_args_list, "cache_writer.drops"
        )

    def test_creates_skips_counter_with_correct_name(self, mock_meter):
        CacheWriterMetrics()

        assert _named_call(
            mock_meter.create_counter.call_args_list, "cache_writer.skips"
        )

    def test_creates_abandoned_counter_with_correct_name(self, mock_meter):
        CacheWriterMetrics()

        assert _named_call(
            mock_meter.create_counter.call_args_list, "cache_writer.abandoned"
        )

    def test_queue_depth_unit_is_op(self, mock_meter):
        CacheWriterMetrics()

        c = _named_call(
            mock_meter.create_up_down_counter.call_args_list,
            "cache_writer.queue_depth",
        )
        assert c.kwargs.get("unit") == "{op}"

    def test_flush_latency_unit_is_ms(self, mock_meter):
        CacheWriterMetrics()

        c = _named_call(
            mock_meter.create_histogram.call_args_list,
            "cache_writer.flush_latency",
        )
        assert c.kwargs.get("unit") == "ms"

    def test_flush_ops_unit_is_op(self, mock_meter):
        CacheWriterMetrics()

        c = _named_call(
            mock_meter.create_counter.call_args_list, "cache_writer.flush_ops"
        )
        assert c.kwargs.get("unit") == "{op}"

    def test_drops_unit_is_op(self, mock_meter):
        CacheWriterMetrics()

        c = _named_call(mock_meter.create_counter.call_args_list, "cache_writer.drops")
        assert c.kwargs.get("unit") == "{op}"

    def test_skips_unit_is_op(self, mock_meter):
        CacheWriterMetrics()

        c = _named_call(mock_meter.create_counter.call_args_list, "cache_writer.skips")
        assert c.kwargs.get("unit") == "{op}"

    def test_abandoned_unit_is_op(self, mock_meter):
        CacheWriterMetrics()

        c = _named_call(
            mock_meter.create_counter.call_args_list, "cache_writer.abandoned"
        )
        assert c.kwargs.get("unit") == "{op}"


class TestRecordFlush:

    def test_increments_flush_ops_counter_by_batch_size(self, metrics, mock_flush_ops):
        metrics.record_flush(QUEUE_REF, ops_count=7, latency_ms=12.5)

        mock_flush_ops.add.assert_called_once_with(7, {"queue_ref": QUEUE_REF})

    def test_records_flush_latency_histogram(self, metrics, mock_flush_latency):
        metrics.record_flush(QUEUE_REF, ops_count=7, latency_ms=12.5)

        mock_flush_latency.record.assert_called_once_with(
            12.5, {"queue_ref": QUEUE_REF}
        )

    def test_does_nothing_when_telemetry_disabled(
        self,
        telemetry_disabled,
        mock_flush_ops,
        mock_flush_latency,
    ):
        metrics = CacheWriterMetrics()

        metrics.record_flush(QUEUE_REF, ops_count=7, latency_ms=12.5)

        mock_flush_ops.add.assert_not_called()
        mock_flush_latency.record.assert_not_called()


class TestRecordDrop:

    def test_increments_drops_counter_by_one_by_default(self, metrics, mock_drops):
        metrics.record_drop(QUEUE_REF)

        mock_drops.add.assert_called_once_with(1, {"queue_ref": QUEUE_REF})

    def test_increments_drops_counter_by_provided_count(self, metrics, mock_drops):
        metrics.record_drop(QUEUE_REF, count=4)

        mock_drops.add.assert_called_once_with(4, {"queue_ref": QUEUE_REF})

    def test_does_nothing_when_telemetry_disabled(self, telemetry_disabled, mock_drops):
        metrics = CacheWriterMetrics()

        metrics.record_drop(QUEUE_REF)

        mock_drops.add.assert_not_called()


class TestRecordSkip:

    def test_unregistered_skip_adds_one_with_reason_and_queue_ref(
        self, metrics, mock_skips
    ):
        metrics.record_skip("unregistered", QUEUE_REF)

        mock_skips.add.assert_called_once_with(
            1, {"reason": "unregistered", "queue_ref": QUEUE_REF}
        )

    @pytest.mark.parametrize(
        "record",
        [
            lambda m: m.record_skip("unbound"),
            lambda m: m.record_skip("unbound", None),
        ],
        ids=["queue_ref_omitted", "queue_ref_none"],
    )
    def test_unbound_skip_adds_one_with_reason_only(self, metrics, mock_skips, record):
        # Asserted as the whole attribute dict, so an implementation that
        # exports `queue_ref: None` or a placeholder such as "unknown" fails:
        # an unbound skip has no stream to name. The explicit-None form is
        # the one `writer_for_op()` uses.
        record(metrics)

        mock_skips.add.assert_called_once_with(1, {"reason": "unbound"})

    def test_does_nothing_when_telemetry_disabled(self, telemetry_disabled, mock_skips):
        metrics = CacheWriterMetrics()

        metrics.record_skip("unregistered", QUEUE_REF)

        mock_skips.add.assert_not_called()


class TestRecordQueueDepth:
    """
    The layer is stateless: the writer passes the depth it last reported as
    ``previous``, and only the difference is added. Several writers report
    under one ``queue_ref`` at once, so a baseline held here would let one
    writer's sample cancel another's.
    """

    def test_records_an_increase_as_a_positive_delta(self, metrics, mock_queue_depth):
        metrics.record_queue_depth(QUEUE_REF, depth=8, previous=3)

        mock_queue_depth.add.assert_called_once_with(5, {"queue_ref": QUEUE_REF})

    def test_records_a_decrease_as_a_negative_delta(self, metrics, mock_queue_depth):
        metrics.record_queue_depth(QUEUE_REF, depth=2, previous=10)

        mock_queue_depth.add.assert_called_once_with(-8, {"queue_ref": QUEUE_REF})

    def test_first_sample_against_a_zero_previous_is_the_full_depth(
        self, metrics, mock_queue_depth
    ):
        metrics.record_queue_depth(QUEUE_REF, depth=5, previous=0)

        mock_queue_depth.add.assert_called_once_with(5, {"queue_ref": QUEUE_REF})

    @pytest.mark.parametrize("depth", [0, 7], ids=["zero", "non_zero"])
    def test_does_not_emit_when_depth_equals_previous(
        self, metrics, mock_queue_depth, depth
    ):
        # The zero case is a writer that never reported a non-zero depth
        # stopping: its final zero must leave the series untouched.
        metrics.record_queue_depth(QUEUE_REF, depth=depth, previous=depth)

        mock_queue_depth.add.assert_not_called()

    def test_identical_calls_each_add_their_delta(self, metrics, mock_queue_depth):
        # A layer that remembered the last sample would treat the second call
        # as no change; this one computes each delta from `previous` alone.
        metrics.record_queue_depth(QUEUE_REF, depth=5, previous=0)
        metrics.record_queue_depth(QUEUE_REF, depth=5, previous=0)

        assert mock_queue_depth.add.call_count == 2

    def test_does_nothing_when_telemetry_disabled(
        self, telemetry_disabled, mock_queue_depth
    ):
        metrics = CacheWriterMetrics()

        metrics.record_queue_depth(QUEUE_REF, depth=5, previous=0)

        mock_queue_depth.add.assert_not_called()


class TestRecordAbandoned:

    def test_adds_the_count_with_the_queue_ref(self, metrics, mock_abandoned):
        metrics.record_abandoned(QUEUE_REF, 105)

        mock_abandoned.add.assert_called_once_with(105, {"queue_ref": QUEUE_REF})

    def test_does_nothing_when_telemetry_disabled(
        self, telemetry_disabled, mock_abandoned
    ):
        metrics = CacheWriterMetrics()

        metrics.record_abandoned(QUEUE_REF, 105)

        mock_abandoned.add.assert_not_called()


class TestExportedAttributeKey:
    """
    Every instrument identifies its stream by ``queue_ref``, never
    ``queue_id``. The distinction is not cosmetic: these writers exist only
    for non-durable queues, whose id is the stream's reconnect token, so an
    attribute named ``queue_id`` would invite a caller to pass the real one.
    The one series without a ``queue_ref`` is an ``unbound`` skip, which has
    no stream to name (pinned in ``TestRecordSkip``).
    """

    @pytest.mark.parametrize(
        "record, instrument_fixture",
        [
            (
                lambda m: m.record_flush(QUEUE_REF, ops_count=1, latency_ms=1.0),
                "mock_flush_ops",
            ),
            (lambda m: m.record_drop(QUEUE_REF), "mock_drops"),
            (
                lambda m: m.record_queue_depth(QUEUE_REF, depth=1, previous=0),
                "mock_queue_depth",
            ),
            (lambda m: m.record_abandoned(QUEUE_REF, 1), "mock_abandoned"),
        ],
        ids=["record_flush", "record_drop", "record_queue_depth", "record_abandoned"],
    )
    def test_attributes_are_keyed_on_queue_ref(
        self, metrics, record, instrument_fixture, request
    ):
        instrument = request.getfixturevalue(instrument_fixture)

        record(metrics)

        assert set(instrument.add.call_args.args[1]) == {"queue_ref"}

    def test_flush_latency_attributes_are_keyed_on_queue_ref(
        self, metrics, mock_flush_latency
    ):
        metrics.record_flush(QUEUE_REF, ops_count=1, latency_ms=1.0)

        assert set(mock_flush_latency.record.call_args.args[1]) == {"queue_ref"}

    def test_attribute_value_is_passed_through_unchanged(self, metrics, mock_drops):
        # The redaction is the CALLER's job (see CacheWriter), so this layer
        # must not transform the reference it is handed -- a series recorded
        # here has to join the span attribute carrying the same value.
        metrics.record_drop(QUEUE_REF)

        assert mock_drops.add.call_args.args[1]["queue_ref"] == QUEUE_REF


class TestTelemetryDisabled:

    def test_does_not_create_meter_when_telemetry_disabled(
        self, telemetry_disabled, mock_meter
    ):
        CacheWriterMetrics()

        mock_meter.create_up_down_counter.assert_not_called()
        mock_meter.create_histogram.assert_not_called()
        mock_meter.create_counter.assert_not_called()

    def test_does_not_create_meter_when_only_tracing_enabled(
        self, tracing_only, mock_meter
    ):
        # Metrics must gate on metrics_enabled, not tracing_enabled.
        CacheWriterMetrics()

        mock_meter.create_up_down_counter.assert_not_called()
        mock_meter.create_histogram.assert_not_called()
        mock_meter.create_counter.assert_not_called()


class TestSingleton:

    def test_module_level_singleton_is_cache_writer_metrics_instance(self):
        assert isinstance(cache_writer_metrics, CacheWriterMetrics)

    def test_singleton_is_exported_from_module(self):
        assert cache_writer_metrics_module.cache_writer_metrics is cache_writer_metrics

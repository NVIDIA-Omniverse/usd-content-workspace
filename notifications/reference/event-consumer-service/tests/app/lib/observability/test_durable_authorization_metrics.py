# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import MagicMock

import pytest

from app.lib.observability import (
    durable_authorization_metrics as durable_authorization_metrics_module,
)
from app.lib.observability.durable_authorization_metrics import (
    DurableAuthorizationMetrics,
    durable_authorization_metrics,
)

EVENTS_DENIED = "durable_queue.events_denied_total"
GRANT_GAPS = "durable_queue.consume_grant_gaps_total"

# Pinned verbatim: the description is what an operator reads next to the
# series, and it states that the counter counts checks, not streams.
GRANT_GAPS_DESCRIPTION = (
    "Durable consume connect-time checks (at most one per queue and "
    "principal per pod every ten minutes) that found the principal "
    "lacks a storage permission the queue's filters need, counted "
    "once per missing action"
)

EVENT_TYPE = "omni.storage.dir_deleted"
REASON = "missing_storage_grant"
ACTION = "consume-all-storage-delete-events"


@pytest.fixture
def mock_events_denied():
    return MagicMock()


@pytest.fixture
def mock_grant_gaps():
    return MagicMock()


@pytest.fixture(autouse=True)
def setup_mock_meter(mock_meter, mock_events_denied, mock_grant_gaps):
    instruments = {EVENTS_DENIED: mock_events_denied, GRANT_GAPS: mock_grant_gaps}

    def _create_counter(name, **_kwargs):
        return instruments[name]

    mock_meter.create_counter.side_effect = _create_counter


def _counter_call(mock_meter, name):
    return next(
        c for c in mock_meter.create_counter.call_args_list if c.args[0] == name
    )


@pytest.fixture
def metrics():
    return DurableAuthorizationMetrics()


class TestInstruments:

    def test_creates_the_events_denied_counter(self, mock_meter):
        DurableAuthorizationMetrics()

        assert _counter_call(mock_meter, EVENTS_DENIED)

    def test_creates_the_grant_gaps_counter(self, mock_meter):
        DurableAuthorizationMetrics()

        assert _counter_call(mock_meter, GRANT_GAPS)

    def test_creates_exactly_the_two_counters(self, mock_meter):
        DurableAuthorizationMetrics()

        names = {c.args[0] for c in mock_meter.create_counter.call_args_list}
        assert names == {EVENTS_DENIED, GRANT_GAPS}

    def test_events_denied_unit_is_event(self, mock_meter):
        DurableAuthorizationMetrics()

        assert _counter_call(mock_meter, EVENTS_DENIED).kwargs["unit"] == "{event}"

    def test_grant_gaps_unit_is_check(self, mock_meter):
        # A check, not a stream: a reconnect inside the dedup window adds
        # nothing, and one check can add one per missing action.
        DurableAuthorizationMetrics()

        assert _counter_call(mock_meter, GRANT_GAPS).kwargs["unit"] == "{check}"

    def test_grant_gaps_description_says_it_counts_checks(self, mock_meter):
        DurableAuthorizationMetrics()

        description = _counter_call(mock_meter, GRANT_GAPS).kwargs["description"]
        assert description == GRANT_GAPS_DESCRIPTION


class TestRecordEventDenied:

    def test_adds_one_with_the_event_type_and_reason(self, metrics, mock_events_denied):
        metrics.record_event_denied(EVENT_TYPE, REASON)

        mock_events_denied.add.assert_called_once_with(
            1, {"event_type": EVENT_TYPE, "reason": REASON}
        )

    def test_does_not_touch_the_grant_gaps_counter(self, metrics, mock_grant_gaps):
        metrics.record_event_denied(EVENT_TYPE, REASON)

        mock_grant_gaps.add.assert_not_called()

    def test_does_nothing_when_telemetry_disabled(
        self, telemetry_disabled, mock_events_denied
    ):
        metrics = DurableAuthorizationMetrics()

        metrics.record_event_denied(EVENT_TYPE, REASON)

        mock_events_denied.add.assert_not_called()

    def test_does_nothing_when_only_tracing_enabled(
        self, tracing_only, mock_events_denied
    ):
        metrics = DurableAuthorizationMetrics()

        metrics.record_event_denied(EVENT_TYPE, REASON)

        mock_events_denied.add.assert_not_called()


class TestRecordGrantGap:

    def test_adds_one_with_the_action(self, metrics, mock_grant_gaps):
        metrics.record_grant_gap(ACTION)

        mock_grant_gaps.add.assert_called_once_with(1, {"action": ACTION})

    def test_does_not_touch_the_events_denied_counter(
        self, metrics, mock_events_denied
    ):
        metrics.record_grant_gap(ACTION)

        mock_events_denied.add.assert_not_called()

    def test_does_nothing_when_telemetry_disabled(
        self, telemetry_disabled, mock_grant_gaps
    ):
        metrics = DurableAuthorizationMetrics()

        metrics.record_grant_gap(ACTION)

        mock_grant_gaps.add.assert_not_called()

    def test_does_nothing_when_only_tracing_enabled(
        self, tracing_only, mock_grant_gaps
    ):
        metrics = DurableAuthorizationMetrics()

        metrics.record_grant_gap(ACTION)

        mock_grant_gaps.add.assert_not_called()


class TestTelemetryDisabled:

    def test_does_not_create_counters_when_telemetry_disabled(
        self, telemetry_disabled, mock_meter
    ):
        DurableAuthorizationMetrics()

        mock_meter.create_counter.assert_not_called()

    def test_does_not_create_counters_when_only_tracing_enabled(
        self, tracing_only, mock_meter
    ):
        # Metrics must gate on metrics_enabled, not tracing_enabled.
        DurableAuthorizationMetrics()

        mock_meter.create_counter.assert_not_called()


class TestSingleton:

    def test_module_level_singleton_is_an_instance(self):
        assert isinstance(durable_authorization_metrics, DurableAuthorizationMetrics)

    def test_singleton_is_exported_from_module(self):
        assert (
            durable_authorization_metrics_module.durable_authorization_metrics
            is durable_authorization_metrics
        )

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for the per-stream refusal reporter in
``app.lib.rabbitmq.durable_denials``: flushing held refusals, closing, the
logs of a reporting failure, and the event-loop timer.

The reporter is driven with an injected clock and a directly called
``flush_due``, so its 60-second windows pass instantly. Its event-loop timer
is exercised only where the timer itself is under test: there the window ends
a few milliseconds of real time after the refusal that set it, or, for the
cases that follow the event loop's own clock (``_LoopClock``), 0.05 s or
0.2 s after it.
"""

import asyncio
import logging

import pytest
from notification_common.storage.event_types import STORAGE_DELETED, STORAGE_DIR_DELETED

from app.lib.rabbitmq import durable_denials
from app.lib.rabbitmq.durable_denials import DurableDenialReporter
from tests.fixtures.exception_text import SENTINEL_EXCEPTION_TEXT, record_text
from tests.app.lib.rabbitmq.durable_denials.samples import (
    PRINCIPAL,
    QUEUE_ID,
    START,
    WINDOW_SECONDS,
)


class _LoopClock:
    """
    A clock that follows the running event loop's own clock, as the
    reporter's timer does, plus a shift the test adds to. Moving it forward
    by most of a window lets the rest of the window pass in real time.
    """

    def __init__(self):
        self._loop = asyncio.get_running_loop()
        self._offset = START - self._loop.time()

    def __call__(self) -> float:
        return self._loop.time() + self._offset

    def shift(self, seconds: float) -> None:
        self._offset += seconds


def _dropped(records) -> int:
    return sum(record.dropped_events for record in records)


class TestFlushDue:
    def test_logs_held_refusals_once_their_window_has_ended(
        self, reporter, clock, denial_lines
    ):
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(1)
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(WINDOW_SECONDS - 1)

        reporter.flush_due()

        assert denial_lines()[-1].dropped_events == 2

    def test_the_flushed_line_reports_the_window(self, reporter, clock, denial_lines):
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(WINDOW_SECONDS)

        reporter.flush_due()

        assert denial_lines()[-1].period_seconds == WINDOW_SECONDS

    def test_logs_nothing_before_the_window_has_ended(
        self, reporter, clock, denial_lines
    ):
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(WINDOW_SECONDS - 1)

        reporter.flush_due()

        assert len(denial_lines()) == 1

    def test_logs_nothing_when_nothing_is_held(self, reporter, clock, denial_lines):
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(WINDOW_SECONDS)

        reporter.flush_due()

        assert len(denial_lines()) == 1

    def test_flushes_only_the_keys_whose_window_has_ended(
        self, reporter, clock, denial_lines
    ):
        reporter.record(STORAGE_DELETED)
        reporter.record(STORAGE_DELETED)
        clock.advance(30)
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(WINDOW_SECONDS - 30)

        reporter.flush_due()

        assert [r.event_type for r in denial_lines()[2:]] == [STORAGE_DELETED]


class TestReportingFailureLogs:
    """
    A refusal that cannot be reported, or held refusals that cannot be
    flushed on close, are logged at DEBUG naming the queue, with the
    traceback's frames and the exception's class, never its text.
    """

    @pytest.fixture
    def record_failure(self, reporter, logs, mocker):
        mocker.patch.object(
            reporter, "_record", side_effect=RuntimeError(SENTINEL_EXCEPTION_TEXT)
        )

        reporter.record(STORAGE_DIR_DELETED)

        (record,) = [
            r
            for r in logs.records
            if r.getMessage().startswith("Could not report a refused durable event")
        ]
        return record

    @pytest.fixture
    def flush_failure(self, reporter, logs, mocker):
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)
        mocker.patch.object(
            reporter, "_emit", side_effect=RuntimeError(SENTINEL_EXCEPTION_TEXT)
        )

        reporter.close()

        (record,) = [
            r
            for r in logs.records
            if r.getMessage().startswith("Could not flush refused durable events")
        ]
        return record

    def test_a_record_failure_names_the_queue(self, record_failure):
        assert record_failure.getMessage() == (
            f"Could not report a refused durable event for queue {QUEUE_ID}"
        )

    def test_a_record_failure_is_logged_at_debug(self, record_failure):
        assert record_failure.levelno == logging.DEBUG

    def test_a_record_failure_keeps_the_frames(self, record_failure):
        assert "in record" in record_failure.exc_text

    def test_a_record_failure_holds_no_exception_text(self, record_failure):
        assert SENTINEL_EXCEPTION_TEXT not in record_text(record_failure)

    def test_a_flush_failure_is_logged_at_debug(self, flush_failure):
        assert flush_failure.levelno == logging.DEBUG

    def test_a_flush_failure_keeps_the_frames(self, flush_failure):
        assert "in close" in flush_failure.exc_text

    def test_a_flush_failure_holds_no_exception_text(self, flush_failure):
        assert SENTINEL_EXCEPTION_TEXT not in record_text(flush_failure)


class TestClose:
    def test_logs_the_held_refusals(self, reporter, denial_lines):
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)

        reporter.close()

        assert denial_lines()[-1].dropped_events == 2

    def test_logs_nothing_when_nothing_is_held(self, reporter, denial_lines):
        reporter.record(STORAGE_DIR_DELETED)

        reporter.close()

        assert len(denial_lines()) == 1

    def test_a_second_close_logs_nothing(self, reporter, denial_lines):
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)
        reporter.close()

        reporter.close()

        assert len(denial_lines()) == 2

    def test_a_flush_after_close_logs_nothing(self, reporter, clock, denial_lines):
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)
        reporter.close()
        clock.advance(WINDOW_SECONDS)

        reporter.flush_due()

        assert len(denial_lines()) == 2

    def test_a_refusal_after_close_is_logged_at_once(self, reporter, denial_lines):
        reporter.record(STORAGE_DIR_DELETED)
        reporter.close()

        reporter.record(STORAGE_DIR_DELETED)

        assert [r.dropped_events for r in denial_lines()] == [1, 1]

    def test_swallows_a_failure_to_log(self, reporter, mocker):
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)
        mocker.patch.object(
            durable_denials.logger, "log", side_effect=RuntimeError("boom")
        )

        reporter.close()  # must not raise


class TestEveryRefusalIsInExactlyOneLine:
    def test_the_lines_drop_counts_sum_to_the_refusals_recorded(
        self, reporter, clock, denial_lines
    ):
        recorded = 0

        def _record(count):
            nonlocal recorded
            for _ in range(count):
                reporter.record(STORAGE_DIR_DELETED)
            recorded += count

        _record(1)  # the leading line
        clock.advance(10)
        _record(4)  # held until the flush
        clock.advance(WINDOW_SECONDS)
        reporter.flush_due()
        clock.advance(5)
        _record(3)  # held until close
        reporter.close()

        assert _dropped(denial_lines()) == recorded

    def test_the_sum_holds_across_keys(self, reporter, clock, denial_lines):
        for event_type in (STORAGE_DELETED, STORAGE_DIR_DELETED, STORAGE_DELETED):
            reporter.record(event_type)
        clock.advance(WINDOW_SECONDS)
        reporter.flush_due()
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)
        reporter.close()

        assert _dropped(denial_lines()) == 5


@pytest.mark.asyncio
class TestTimer:
    """
    The event-loop timer that logs held refusals when their window ends. The
    injected clock is set so the window ends a few milliseconds of real time
    after the refusal that sets the timer; the re-arm and failing-flush cases
    use ``_LoopClock`` instead, with windows ending 0.05 s and 0.2 s out.
    """

    TIMER_SLACK_SECONDS = 0.005
    WAIT_LIMIT_SECONDS = 2.0

    async def test_logs_held_refusals_when_the_window_ends(
        self, reporter, clock, denial_lines
    ):
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(WINDOW_SECONDS - self.TIMER_SLACK_SECONDS)
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(self.TIMER_SLACK_SECONDS)

        async with asyncio.timeout(self.WAIT_LIMIT_SECONDS):
            while len(denial_lines()) < 2:
                await asyncio.sleep(self.TIMER_SLACK_SECONDS)

        assert denial_lines()[-1].dropped_events == 1

    async def test_close_cancels_the_timer(self, reporter, clock, mocker):
        call_later = mocker.spy(asyncio.get_running_loop(), "call_later")
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)

        reporter.close()

        assert call_later.spy_return.cancelled()

    async def test_sets_no_timer_when_nothing_is_held(self, reporter, mocker):
        call_later = mocker.spy(asyncio.get_running_loop(), "call_later")

        reporter.record(STORAGE_DIR_DELETED)

        call_later.assert_not_called()

    # For the two cases below, which need the timer to fire more than once or
    # to fire into a failure: the reporter clock follows the event loop's own
    # clock, shifted by the test, so the windows end a fraction of a second of
    # real time after the held refusals.
    FIRST_WINDOW_ENDS_IN_SECONDS = 0.05
    SECOND_WINDOW_ENDS_IN_SECONDS = 0.2

    async def _wait_for(self, condition):
        async with asyncio.timeout(self.WAIT_LIMIT_SECONDS):
            while not condition():
                await asyncio.sleep(self.TIMER_SLACK_SECONDS)

    async def test_re_arms_for_a_later_key_after_flushing_an_earlier_one(
        self, metrics, denial_lines
    ):
        # The first timer flushes the earlier key; the later key's held
        # refusal is logged only if that flush sets the timer again.
        clock = _LoopClock()
        reporter = DurableDenialReporter(QUEUE_ID, PRINCIPAL, clock=clock)
        gap = self.SECOND_WINDOW_ENDS_IN_SECONDS - self.FIRST_WINDOW_ENDS_IN_SECONDS
        try:
            reporter.record(STORAGE_DELETED)
            clock.shift(gap)
            reporter.record(STORAGE_DIR_DELETED)
            clock.shift(WINDOW_SECONDS - self.SECOND_WINDOW_ENDS_IN_SECONDS)
            reporter.record(STORAGE_DELETED)
            reporter.record(STORAGE_DIR_DELETED)

            await self._wait_for(lambda: len(denial_lines()) == 4)
        finally:
            reporter.close()

        assert [r.event_type for r in denial_lines()[2:]] == [
            STORAGE_DELETED,
            STORAGE_DIR_DELETED,
        ]

    async def test_a_flush_that_fails_inside_the_timer_is_swallowed(
        self, metrics, logs, mocker
    ):
        clock = _LoopClock()
        reporter = DurableDenialReporter(QUEUE_ID, PRINCIPAL, clock=clock)
        reporter.record(STORAGE_DIR_DELETED)
        clock.shift(WINDOW_SECONDS - self.FIRST_WINDOW_ENDS_IN_SECONDS)
        reporter.record(STORAGE_DIR_DELETED)
        loop_handler = mocker.patch.object(
            asyncio.get_running_loop(), "call_exception_handler"
        )
        mocker.patch.object(
            durable_denials.logger, "log", side_effect=RuntimeError("boom")
        )

        await self._wait_for(
            lambda: any(
                r.getMessage().startswith("Could not flush refused durable events")
                for r in logs.records
            )
        )

        loop_handler.assert_not_called()

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for the per-stream refusal reporter in
``app.lib.rabbitmq.durable_denials``: the lines recording a refusal logs, and
the level each refusal reason logs at.

The reporter is driven with an injected clock, so its 60-second windows pass
instantly.
"""

import logging

import pytest
from notification_common.storage.event_types import (
    STORAGE_CREATED,
    STORAGE_DELETED,
    STORAGE_DIR_DELETED,
)

from app.config.event_permission import EventPermission
from app.config import settings as _settings_module
from app.lib.permissions import permissions
from tests.app.lib.rabbitmq.durable_denials.samples import (
    CONFIGURED_ACTION,
    CONFIGURED_EVENT_TYPE,
    DELETE_ACTION,
    DENIAL_FIELDS,
    DENIAL_LINE_PREFIX,
    OTHER_UNCONFIGURED_EVENT_TYPE,
    PRINCIPAL,
    QUEUE_ID,
    STORAGE_DIR_DELETED_VARIANT,
    UNCONFIGURED_EVENT_TYPE,
    WINDOW_SECONDS,
)


@pytest.fixture
def configured_event_permission(mocker):
    mocker.patch.object(
        _settings_module.settings,
        "event_permissions",
        [EventPermission(event_type=CONFIGURED_EVENT_TYPE, action=CONFIGURED_ACTION)],
    )


@pytest.fixture
def unmapped_storage_type(mocker):
    """No storage type is unmapped with today's table, so drop one from it."""
    table = {
        event_type: action
        for event_type, action in permissions._DURABLE_STORAGE_EVENT_ACTIONS.items()
        if event_type != STORAGE_DIR_DELETED
    }
    mocker.patch.object(permissions, "_DURABLE_STORAGE_EVENT_ACTIONS", table)
    return STORAGE_DIR_DELETED


def _fields(record) -> dict:
    return {name: getattr(record, name) for name in DENIAL_FIELDS}


class TestRecord:
    def test_the_first_refusal_logs_one_line(self, reporter, denial_lines):
        reporter.record(STORAGE_DIR_DELETED)

        assert len(denial_lines()) == 1

    def test_the_first_line_carries_every_field(self, reporter, denial_lines):
        reporter.record(STORAGE_DIR_DELETED)

        assert _fields(denial_lines()[0]) == {
            "queue_id": QUEUE_ID,
            "principal": PRINCIPAL,
            "event_type": STORAGE_DIR_DELETED,
            "reason": "missing_storage_grant",
            "action": DELETE_ACTION,
            "dropped_events": 1,
            "period_seconds": 0,
        }

    def test_the_first_line_names_every_field_in_its_message(
        self, reporter, denial_lines
    ):
        reporter.record(STORAGE_DIR_DELETED)

        assert denial_lines()[0].getMessage() == (
            f"{DENIAL_LINE_PREFIX}: queue_id={QUEUE_ID} principal={PRINCIPAL} "
            f"event_type={STORAGE_DIR_DELETED} reason=missing_storage_grant "
            f"action={DELETE_ACTION} dropped_events=1 period_seconds=0"
        )

    def test_refusals_inside_the_window_log_nothing_more(
        self, reporter, clock, denial_lines
    ):
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(WINDOW_SECONDS - 1)
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)

        assert len(denial_lines()) == 1

    def test_a_refusal_after_the_window_logs_at_once(
        self, reporter, clock, denial_lines
    ):
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(WINDOW_SECONDS)
        reporter.record(STORAGE_DIR_DELETED)

        assert len(denial_lines()) == 2

    def test_a_refusal_after_the_window_carries_the_held_ones(
        self, reporter, clock, denial_lines
    ):
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(10)
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(WINDOW_SECONDS)
        reporter.record(STORAGE_DIR_DELETED)

        assert denial_lines()[-1].dropped_events == 3

    def test_a_later_line_reports_the_time_since_the_previous_one(
        self, reporter, clock, denial_lines
    ):
        reporter.record(STORAGE_DIR_DELETED)
        clock.advance(75)
        reporter.record(STORAGE_DIR_DELETED)

        assert denial_lines()[-1].period_seconds == 75

    def test_keys_debounce_independently(self, reporter, denial_lines):
        reporter.record(STORAGE_DELETED)
        reporter.record(STORAGE_DIR_DELETED)

        assert [r.event_type for r in denial_lines()] == [
            STORAGE_DELETED,
            STORAGE_DIR_DELETED,
        ]

    def test_counts_every_refusal(self, reporter, metrics):
        for _ in range(5):
            reporter.record(STORAGE_DIR_DELETED)

        assert metrics.record_event_denied.call_count == 5

    def test_counts_with_the_event_type_and_reason(self, reporter, metrics):
        reporter.record(STORAGE_DIR_DELETED)

        metrics.record_event_denied.assert_called_once_with(
            STORAGE_DIR_DELETED, "missing_storage_grant"
        )

    @pytest.mark.parametrize("event_type", [UNCONFIGURED_EVENT_TYPE, None])
    def test_an_unclassified_refusal_is_counted_as_other(
        self, reporter, metrics, event_type
    ):
        reporter.record(event_type)

        metrics.record_event_denied.assert_called_once_with("other", "unclassified")

    @pytest.mark.parametrize("event_type", [UNCONFIGURED_EVENT_TYPE, None])
    def test_an_unclassified_refusal_is_logged_as_other(
        self, reporter, denial_lines, event_type
    ):
        reporter.record(event_type)

        assert denial_lines()[0].event_type == "other"

    def test_a_spelling_variant_is_counted_under_its_storage_type(
        self, reporter, metrics
    ):
        reporter.record(STORAGE_DIR_DELETED_VARIANT)

        metrics.record_event_denied.assert_called_once_with(
            STORAGE_DIR_DELETED, "missing_storage_grant"
        )

    def test_a_spelling_variant_is_logged_under_its_storage_type(
        self, reporter, denial_lines
    ):
        reporter.record(STORAGE_DIR_DELETED_VARIANT)

        assert denial_lines()[0].event_type == STORAGE_DIR_DELETED

    def test_a_spelling_variant_line_names_its_storage_types_action(
        self, reporter, denial_lines
    ):
        reporter.record(STORAGE_DIR_DELETED_VARIANT)

        assert denial_lines()[0].action == DELETE_ACTION

    def test_spellings_of_one_type_share_one_debounce_key(self, reporter, denial_lines):
        reporter.record(STORAGE_DIR_DELETED)
        reporter.record(STORAGE_DIR_DELETED_VARIANT)

        assert len(denial_lines()) == 1

    def test_a_configured_type_variant_is_counted_under_the_configured_type(
        self, reporter, metrics, configured_event_permission
    ):
        reporter.record(CONFIGURED_EVENT_TYPE.upper())

        metrics.record_event_denied.assert_called_once_with(
            CONFIGURED_EVENT_TYPE, "configured_permission_denied"
        )

    def test_unclassified_types_share_one_debounce_key(self, reporter, denial_lines):
        reporter.record(UNCONFIGURED_EVENT_TYPE)
        reporter.record(OTHER_UNCONFIGURED_EVENT_TYPE)

        assert len(denial_lines()) == 1

    def test_an_unclassified_line_names_no_action(self, reporter, denial_lines):
        reporter.record(UNCONFIGURED_EVENT_TYPE)

        assert denial_lines()[0].action == "none"

    def test_a_configured_denial_names_the_configured_action(
        self, reporter, denial_lines, configured_event_permission
    ):
        reporter.record(CONFIGURED_EVENT_TYPE)

        assert denial_lines()[0].action == CONFIGURED_ACTION

    def test_swallows_a_failure_to_classify(self, reporter, mocker):
        mocker.patch.object(
            permissions, "durable_denial_cause", side_effect=RuntimeError("boom")
        )

        reporter.record(STORAGE_DIR_DELETED)  # must not raise

    def test_swallows_a_failure_to_count(self, reporter, metrics):
        metrics.record_event_denied.side_effect = RuntimeError("boom")

        reporter.record(STORAGE_DIR_DELETED)  # must not raise


class TestLogLevelByReason:
    """
    A configured-permission denial can be filtering the deployment intends,
    so it is INFO; every other reason is a grant gap and is WARNING.
    """

    def test_a_configured_permission_denial_is_info(
        self, reporter, denial_lines, configured_event_permission
    ):
        reporter.record(CONFIGURED_EVENT_TYPE)

        assert denial_lines()[0].levelno == logging.INFO

    def test_a_missing_storage_grant_is_warning(self, reporter, denial_lines):
        reporter.record(STORAGE_CREATED)

        assert denial_lines()[0].levelno == logging.WARNING

    def test_an_unmapped_storage_type_is_warning(
        self, reporter, denial_lines, unmapped_storage_type
    ):
        reporter.record(unmapped_storage_type)

        assert denial_lines()[0].levelno == logging.WARNING

    def test_an_unclassified_refusal_is_warning(self, reporter, denial_lines):
        reporter.record(UNCONFIGURED_EVENT_TYPE)

        assert denial_lines()[0].levelno == logging.WARNING

    def test_an_unmapped_storage_line_names_its_reason(
        self, reporter, denial_lines, unmapped_storage_type
    ):
        reporter.record(unmapped_storage_type)

        assert denial_lines()[0].reason == "unmapped_storage_type"

    def test_a_configured_permission_line_names_its_reason(
        self, reporter, denial_lines, configured_event_permission
    ):
        reporter.record(CONFIGURED_EVENT_TYPE)

        assert denial_lines()[0].reason == "configured_permission_denied"

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the per-event outcomes the publish handlers report.

`report_publishing_outcome` and `report_publishing_outcomes` hand each event's
outcome to notification-common's `set_response_detail`, which these tests
patch. What the records then hold is pinned end to end by
tests/integration_tests/access_records/test_publishing_outcomes.py, including
that the library leaves the outcomes out of the records of a call whose
handler reported them and then failed.
"""

import logging

import pytest
from notification_common.rabbitmq.publisher import (
    FailedPublishingResult,
    SuccessfulPublishingResult,
)

from app.lib.observability import access_log_outcomes
from app.lib.observability.access_log_outcomes import (
    publishing_outcome,
    report_publishing_outcome,
    report_publishing_outcomes,
)

# A failure reason as notification-common words it for the client.
FAILURE_REASON = "Service is shutting down"

# Text in an error raised while reporting, which the warning must not quote.
ERROR_TEXT_SENTINEL = "error-text-sentinel-q9v"

WARNING_PREFIX = "Could not report a publishing outcome to the access log: "


@pytest.fixture
def succeeded(mocked_omni_event):
    return SuccessfulPublishingResult(event=mocked_omni_event)


@pytest.fixture
def failed(mocked_omni_event):
    return FailedPublishingResult(event=mocked_omni_event, reason=FAILURE_REASON)


@pytest.fixture
def set_response_detail(mocker):
    """Replace the library's `set_response_detail`, as the module calls it."""
    return mocker.patch.object(
        access_log_outcomes, "set_response_detail", autospec=True
    )


@pytest.fixture
def outcome_warnings(caplog):
    """Return a reader of the module's WARNING messages logged so far."""
    caplog.set_level(logging.WARNING, logger=access_log_outcomes.__name__)

    def _read() -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.name == access_log_outcomes.__name__
        ]

    return _read


class TestPublishingOutcome:
    """An outcome uses the API's own `PublishingResult` field names."""

    def test_success_is_success_alone(self, succeeded):
        assert publishing_outcome(succeeded) == {"success": True}

    def test_failure_carries_the_client_s_reason_verbatim(self, failed):
        assert publishing_outcome(failed) == {
            "success": False,
            "failure_reason": FAILURE_REASON,
        }

    @pytest.mark.parametrize("reason", ["", None], ids=["empty", "none"])
    def test_failure_without_a_reason_has_no_reason_key(
        self, mocked_omni_event, reason
    ):
        result = FailedPublishingResult(event=mocked_omni_event, reason=reason)

        assert publishing_outcome(result) == {"success": False}


class TestReportPublishingOutcome:
    """A single publish reports its event's outcome as one mapping."""

    def test_reports_the_outcome_as_a_mapping(self, set_response_detail, failed):
        report_publishing_outcome(failed)

        set_response_detail.assert_called_once_with(
            {"success": False, "failure_reason": FAILURE_REASON}
        )

    def test_never_raises_on_a_malformed_result(self, set_response_detail):
        # The event is already published, so a report that fails must not
        # fail the call.
        assert report_publishing_outcome(object()) is None

    def test_never_raises_when_the_library_does(self, set_response_detail, failed):
        set_response_detail.side_effect = RuntimeError(ERROR_TEXT_SENTINEL)

        assert report_publishing_outcome(failed) is None

    def test_warns_naming_only_the_error_s_class(
        self, set_response_detail, failed, outcome_warnings
    ):
        set_response_detail.side_effect = RuntimeError(ERROR_TEXT_SENTINEL)
        report_publishing_outcome(failed)

        assert outcome_warnings() == [f"{WARNING_PREFIX}RuntimeError"]


class TestReportPublishingOutcomes:
    """A batch reports one outcome per event, in the results' order."""

    def test_reports_one_outcome_per_result_in_order(
        self, set_response_detail, succeeded, failed
    ):
        report_publishing_outcomes([succeeded, failed, succeeded])

        set_response_detail.assert_called_once_with(
            [
                {"success": True},
                {"success": False, "failure_reason": FAILURE_REASON},
                {"success": True},
            ]
        )

    def test_reports_an_empty_list_for_no_results(self, set_response_detail):
        report_publishing_outcomes([])

        set_response_detail.assert_called_once_with([])

    @pytest.mark.parametrize(
        "results",
        [
            pytest.param(None, id="none"),
            pytest.param([object()], id="malformed-result"),
        ],
    )
    def test_never_raises_on_malformed_results(self, set_response_detail, results):
        assert report_publishing_outcomes(results) is None

    def test_reports_nothing_when_a_result_is_malformed(
        self, set_response_detail, succeeded
    ):
        # A partial list would misalign every later outcome with its event's
        # record, so nothing is reported.
        report_publishing_outcomes([succeeded, object()])

        set_response_detail.assert_not_called()

    def test_warns_naming_only_the_error_s_class(
        self, set_response_detail, succeeded, outcome_warnings
    ):
        set_response_detail.side_effect = ValueError(ERROR_TEXT_SENTINEL)
        report_publishing_outcomes([succeeded])

        assert outcome_warnings() == [f"{WARNING_PREFIX}ValueError"]


class TestReportWithTheRealLibrary:
    """Outside a call, as with access records off, the library ignores the
    report, and nothing is logged."""

    def test_single_report_outside_a_call_logs_nothing(
        self, succeeded, outcome_warnings
    ):
        report_publishing_outcome(succeeded)

        assert outcome_warnings() == []

    def test_batch_report_outside_a_call_logs_nothing(
        self, succeeded, outcome_warnings
    ):
        report_publishing_outcomes([succeeded])

        assert outcome_warnings() == []

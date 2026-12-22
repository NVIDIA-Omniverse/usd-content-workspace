# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Each published event's outcome, reported into its access record.

A publish call answers OK (gRPC) or 200 (REST) even when an event in it failed
to publish, for example while the service is shutting down, so the call's
``response.status`` alone does not say whether an event was published. The
publish handlers therefore report each event's outcome to notification-common
with ``set_response_detail``, which adds it to ``response.detail`` of the
event's record: the single record of a ``publish_event`` call, or record *i*
of an unwound ``batch_publish_events`` call for event *i*. ``response.status``
stays the call's status.

An outcome is ``{"success": True}``, or ``{"success": False, "failure_reason":
<reason>}`` for an event that failed, without ``failure_reason`` when the
reason is empty. The keys are the API's own ``PublishingResult`` field names,
so an operator reading a record and a client reading the response see the same
words, and the reason is the text the client receives. The keys never collide
with the library's call-level ``code`` and ``message``, and a record of an OK
call never carries an error ``message``.

The reason is recorded verbatim, an exception to the rule that telemetry names
an error's class rather than quoting its text. notification-common builds it
from fixed phrases wherever the exception text would carry a repr or the
broker's address, so it never holds an event's message, its occurred_at or the
caller's identity.

The library applies the detail only to a call that succeeded (gRPC OK, REST
status below 400). A call that failed as a whole, or was cancelled, keeps only
the call's error ``response`` on every record. With access logs off, or for an
operation the filter drops, the report has no effect. Reporting never raises,
so it can never fail a publish that has already happened: a report that fails
is logged as a WARNING naming the error's class, and the call's records are
written without the outcome.
"""

import logging
from collections.abc import Sequence
from typing import Any

from notification_common.access_log import set_response_detail
from notification_common.rabbitmq.publisher import PublishingResult

logger = logging.getLogger(__name__)

# The API's own PublishingResult field names.
_SUCCESS = "success"
_FAILURE_REASON = "failure_reason"


def publishing_outcome(result: PublishingResult) -> dict[str, Any]:
    """
    Return one event's outcome, as its access record's ``response.detail``.

    :param result: The event's publishing result
    :return: ``{"success": True}`` for a published event, else
        ``{"success": False, "failure_reason": <the reason>}``, without
        ``failure_reason`` when the reason is empty or ``None``
    """
    if result.success:
        return {_SUCCESS: True}
    outcome: dict[str, Any] = {_SUCCESS: False}
    if result.reason:
        outcome[_FAILURE_REASON] = result.reason
    return outcome


def report_publishing_outcome(result: PublishingResult) -> None:
    """
    Report a single publish's outcome into its call's access record.

    Call it from the handler, after the event was published. Never raises.

    :param result: The event's publishing result
    """
    try:
        set_response_detail(publishing_outcome(result))
    except Exception as error:
        _warn_unreported(error)


def report_publishing_outcomes(results: Sequence[PublishingResult]) -> None:
    """
    Report a batch's outcomes into its call's access records, one per event.

    Call it from the handler, after the batch was published. Element *i* goes
    to the record of event *i*, so ``results`` must be in request order, as
    ``publisher.batch_publish`` returns them. Never raises.

    :param results: The events' publishing results, in request order
    """
    try:
        set_response_detail([publishing_outcome(result) for result in results])
    except Exception as error:
        _warn_unreported(error)


def _warn_unreported(error: Exception) -> None:
    """
    Log that an outcome could not be reported, naming the error's class only.

    The text is left out: it could quote whatever malformed result caused it.
    The call's records are still written, without the outcome.
    """
    logger.warning(
        "Could not report a publishing outcome to the access log: %s",
        type(error).__name__,
    )

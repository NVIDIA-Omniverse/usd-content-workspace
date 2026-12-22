# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for ``app.lib.rabbitmq.dead_letter_limit_check``, the warn-only
check a dead-letter browse session runs in the background when it opens.

The dead-letter queue has no delivery limit argument and no dead-letter
exchange, so without a policy that sets ``delivery-limit`` RabbitMQ 4.x
applies its default of 20 and deletes a dead letter, without notice, once
its returns reach it. The check reads the queue's description through the
management API and logs one WARNING when neither the queue's arguments nor
its effective policy sets a limit. It must stay quiet whenever either does,
whatever the value, and whenever it cannot tell; it must never raise into
the session. It runs only while the RabbitMQ management API switch is on,
which every class that runs the check, but the switch-off one, turns on.

The management API read (``read_queue``) and the read slots are replaced at
the module's own names; the read itself is pinned in
``management_api/test_read_queue.py``. The live-broker arm is
``tests/integration_tests/rabbitmq/test_dead_letter_delivery_limit_policy.py``.
"""

import asyncio
import logging

from pathlib import Path

import pytest

from app.config import settings as settings_module
from app.lib.rabbitmq import dead_letter_limit_check, management_api
from app.lib.rabbitmq.dead_letter_limit_check import warn_if_no_delivery_limit
from app.lib.rabbitmq.management_api import ManagementApiReadError

DEAD_LETTER_QUEUE = "events.dlq-under-test"

WARNING_PREFIX = "Dead-letter queue has no delivery limit of its own:"

# The operator guide page and section the warning sends an operator to.
GUIDE_SECTION = 'Dead-letter queue page, "Retuning the bounds"'

# The arguments the service declares the dead-letter queue with: no
# x-delivery-limit among them.
DECLARED_ARGUMENTS = {
    "x-queue-type": "quorum",
    "x-message-ttl": 604800000,
    "x-max-length": 100000,
    "x-overflow": "drop-head",
}

# Bounds every wait on the check. It finishes within a few loop passes; this
# only turns a hang into a failure.
HANG_GUARD_S = 30.0


def _queue(arguments=None, policy=None, **extra):
    """A queue description as ``GET /api/queues/{vhost}/{name}`` returns it."""
    description = {
        "name": DEAD_LETTER_QUEUE,
        "vhost": "/",
        "arguments": DECLARED_ARGUMENTS if arguments is None else arguments,
        "effective_policy_definition": {} if policy is None else policy,
        **extra,
    }
    return description


@pytest.fixture(autouse=True)
def dead_letter_queue_name(mocker):
    mocker.patch.object(
        settings_module.settings, "dead_letter_queue_name", DEAD_LETTER_QUEUE
    )


@pytest.fixture
def broker_answers(mocker):
    """Make ``read_queue`` answer with ``outcome``: a description, or an
    exception to raise. Returns the patched reader."""

    def _install(outcome):
        if isinstance(outcome, BaseException):
            return mocker.patch.object(
                dead_letter_limit_check, "read_queue", side_effect=outcome
            )
        return mocker.patch.object(
            dead_letter_limit_check, "read_queue", return_value=outcome
        )

    return _install


@pytest.fixture
def check_logs(caplog):
    """Every record the check logs, DEBUG included."""
    with caplog.at_level(logging.DEBUG, logger=dead_letter_limit_check.logger.name):
        yield caplog


async def _run_check():
    await asyncio.wait_for(warn_if_no_delivery_limit(), HANG_GUARD_S)


def _warnings(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING]


def _debug_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
class TestWarnsWithoutALimit:
    """Neither the argument nor the effective policy sets a limit: one WARNING."""

    @pytest.mark.parametrize(
        "policy",
        [{}, {"message-ttl": 3600000, "max-length": 500}],
        ids=["no_policy", "a_policy_without_delivery_limit"],
    )
    async def test_logs_one_warning(self, broker_answers, check_logs, policy):
        broker_answers(_queue(policy=policy))

        await _run_check()

        assert len(_warnings(check_logs)) == 1

    async def test_the_warning_starts_with_the_documented_prefix(
        self, broker_answers, check_logs
    ):
        broker_answers(_queue())

        await _run_check()

        assert _warnings(check_logs)[0].getMessage().startswith(WARNING_PREFIX)

    @pytest.mark.parametrize(
        "fragment",
        [
            f"'{DEAD_LETTER_QUEUE}'",
            "default limit of 20",
            "deleted without notice",
            "policyHook.deadLetterPolicy",
            GUIDE_SECTION,
        ],
        ids=["queue", "consequence", "loss", "chart_values", "guide_section"],
    )
    async def test_the_warning_names(self, broker_answers, check_logs, fragment):
        broker_answers(_queue())

        await _run_check()

        assert fragment in _warnings(check_logs)[0].getMessage()

    @pytest.mark.parametrize(
        "policy",
        [[], None, "delivery-limit"],
        ids=["empty_list", "null", "a_string"],
    )
    async def test_an_effective_policy_of_another_shape_warns(
        self, broker_answers, check_logs, policy
    ):
        # The management API renders an empty definition as `[]` on some
        # versions. Anything that is not an object holds no keys, so it warns
        # rather than raising.
        description = _queue()
        description["effective_policy_definition"] = policy
        broker_answers(description)

        await _run_check()

        assert len(_warnings(check_logs)) == 1

    @pytest.mark.parametrize("arguments", [[], None], ids=["empty_list", "null"])
    async def test_arguments_of_another_shape_warn(
        self, broker_answers, check_logs, arguments
    ):
        description = _queue()
        description["arguments"] = arguments
        broker_answers(description)

        await _run_check()

        assert len(_warnings(check_logs)) == 1

    async def test_warns_again_on_the_next_session(self, broker_answers, check_logs):
        # It keeps no state: every browse session checks again.
        broker_answers(_queue())

        await _run_check()
        await _run_check()

        assert len(_warnings(check_logs)) == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
class TestQuietWithALimit:
    """Either source of a limit silences it, whatever the value."""

    @pytest.mark.parametrize(
        "limit", [1000000000, 20, 0, -1], ids=["chart", "twenty", "zero", "unlimited"]
    )
    async def test_a_policy_delivery_limit_logs_no_warning(
        self, broker_answers, check_logs, limit
    ):
        broker_answers(_queue(policy={"delivery-limit": limit}))

        await _run_check()

        assert _warnings(check_logs) == []

    @pytest.mark.parametrize(
        "limit", [1000000, 0, -1], ids=["large", "zero", "unlimited"]
    )
    async def test_an_argument_delivery_limit_logs_no_warning(
        self, broker_answers, check_logs, limit
    ):
        arguments = dict(DECLARED_ARGUMENTS, **{"x-delivery-limit": limit})
        broker_answers(_queue(arguments=arguments))

        await _run_check()

        assert _warnings(check_logs) == []

    async def test_a_policy_limit_beside_other_keys_logs_no_warning(
        self, broker_answers, check_logs
    ):
        broker_answers(_queue(policy={"delivery-limit": 50, "max-length": 10}))

        await _run_check()

        assert _warnings(check_logs) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
class TestQuietWhenItCannotTell:
    """A failed read, or an answer with no effective policy yet, logs DEBUG
    only."""

    @pytest.mark.parametrize(
        "failure",
        [
            ManagementApiReadError("the management API answered HTTP 404"),
            RuntimeError("unexpected"),
            OSError("network unreachable"),
        ],
        ids=["read_error", "unexpected_error", "os_error"],
    )
    async def test_a_failed_read_logs_no_warning(
        self, broker_answers, check_logs, failure
    ):
        broker_answers(failure)

        await _run_check()

        assert _warnings(check_logs) == []

    async def test_a_failed_read_does_not_raise(self, broker_answers):
        broker_answers(RuntimeError("unexpected"))

        assert await asyncio.wait_for(warn_if_no_delivery_limit(), HANG_GUARD_S) is None

    async def test_a_failed_read_logs_one_debug_line_naming_the_queue(
        self, broker_answers, check_logs
    ):
        broker_answers(ManagementApiReadError("the management API answered HTTP 404"))

        await _run_check()

        assert [DEAD_LETTER_QUEUE in line for line in _debug_lines(check_logs)] == [
            True
        ]

    async def test_the_debug_line_names_the_error_by_its_class_only(
        self, broker_answers, check_logs
    ):
        # An error's own text could carry a URL with credentials in it.
        broker_answers(RuntimeError("http://user:s3cret@broker"))

        await _run_check()

        assert "s3cret" not in check_logs.text

    async def test_no_effective_policy_in_the_answer_logs_no_warning(
        self, broker_answers, check_logs
    ):
        # The management API leaves the field out until it has collected the
        # queue's first statistics, so its absence says nothing.
        description = _queue()
        del description["effective_policy_definition"]
        broker_answers(description)

        await _run_check()

        assert _warnings(check_logs) == []

    async def test_no_effective_policy_in_the_answer_logs_debug(
        self, broker_answers, check_logs
    ):
        description = _queue()
        del description["effective_policy_definition"]
        broker_answers(description)

        await _run_check()

        assert len(_debug_lines(check_logs)) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
class TestTheRead:
    """What it reads, and how it shares the background checks' read slots."""

    async def test_reads_the_configured_dead_letter_queue(self, broker_answers):
        reader = broker_answers(_queue(policy={"delivery-limit": 1}))

        await _run_check()

        reader.assert_awaited_once_with(DEAD_LETTER_QUEUE)

    async def test_reads_while_holding_a_read_slot(self, mocker):
        slots = asyncio.Semaphore(1)
        mocker.patch.object(
            dead_letter_limit_check, "get_check_read_slots", return_value=slots
        )
        held_during_read = []

        async def _read(_queue_name):
            held_during_read.append(slots.locked())
            return _queue(policy={"delivery-limit": 1})

        mocker.patch.object(dead_letter_limit_check, "read_queue", side_effect=_read)

        await _run_check()

        assert held_during_read == [True]

    async def test_gives_the_slot_back_after_a_failed_read(
        self, mocker, broker_answers
    ):
        slots = asyncio.Semaphore(1)
        mocker.patch.object(
            dead_letter_limit_check, "get_check_read_slots", return_value=slots
        )
        broker_answers(ManagementApiReadError("refused"))

        await _run_check()

        assert slots.locked() is False

    async def test_waits_for_a_free_slot_before_reading(self, mocker, broker_answers):
        # Every slot is taken, so the read must not start yet.
        slots = asyncio.Semaphore(1)
        await slots.acquire()
        mocker.patch.object(
            dead_letter_limit_check, "get_check_read_slots", return_value=slots
        )
        reader = broker_answers(_queue())
        check = asyncio.create_task(warn_if_no_delivery_limit())
        await asyncio.sleep(0)

        reader_called_while_full = reader.called
        slots.release()
        await asyncio.wait_for(check, HANG_GUARD_S)

        assert reader_called_while_full is False

    async def test_a_cancelled_check_is_cancelled_not_swallowed(self, mocker):
        # The session cancels the check when it ends; the check must let the
        # cancellation through rather than log it as a failed read.
        read_started = asyncio.Event()

        async def _hang(_queue_name):
            read_started.set()
            await asyncio.Event().wait()

        mocker.patch.object(dead_letter_limit_check, "read_queue", side_effect=_hang)
        check = asyncio.create_task(warn_if_no_delivery_limit())
        await asyncio.wait_for(read_started.wait(), HANG_GUARD_S)

        check.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(check, HANG_GUARD_S)


@pytest.mark.asyncio
class TestSkippedWithTheManagementApiOff:
    """
    With the RabbitMQ management API switch off, the product default, the
    check returns at once: no slot, no read and no log line, even for a queue
    that would have warned.
    """

    @pytest.fixture
    def no_limit(self, broker_answers):
        return broker_answers(_queue())

    async def test_reads_nothing(self, no_limit):
        await _run_check()

        no_limit.assert_not_called()

    async def test_takes_no_read_slot(self, mocker, no_limit):
        slots = mocker.patch.object(dead_letter_limit_check, "get_check_read_slots")

        await _run_check()

        slots.assert_not_called()

    async def test_opens_no_management_api_session(self, mocker):
        # The real reader stays in place here, so only the switch keeps the
        # check from reaching it and opening the session.
        get_session = mocker.patch.object(management_api, "get_session")

        await _run_check()

        get_session.assert_not_called()

    async def test_logs_nothing(self, no_limit, check_logs):
        await _run_check()

        assert [
            r
            for r in check_logs.records
            if r.name == dead_letter_limit_check.logger.name
        ] == []


class TestGuideSection:
    def test_the_operator_guide_has_the_section_the_warning_names(self):
        root = Path(__file__).resolve().parents[4]
        page = root / "docs" / "service" / "docs" / "dead-letter-queue.md"
        assert "\n## Retuning the bounds\n" in page.read_text()

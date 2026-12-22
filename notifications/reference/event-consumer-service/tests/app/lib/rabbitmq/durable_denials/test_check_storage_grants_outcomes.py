# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for the connect-time storage grant check in
``app.lib.rabbitmq.durable_denials``: which endings keep or release its claim,
how it asks the permissions service, and its wait for a management API read
slot.
"""

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
import pytest_asyncio
from notification_common.storage.event_types import STORAGE_DIR_DELETED, STORAGE_EVENTS

from app.lib.models.filter_type import FilterType
from app.lib.permissions import permissions
from app.lib.rabbitmq import management_api
from app.lib.rabbitmq.management_api import (
    ManagementApiReadError,
    _TransientReadError,
)
from tests.app.lib.rabbitmq.durable_denials.samples import (
    CREATE_ACTION,
    DELETE_ACTION,
    FOLDER,
    NON_STORAGE_KEYS,
    QUEUE_NAME,
    check,
    derived_keys,
)


# How a first check ends, set up on the permission and bindings fakes. A check
# that reaches a verdict, or whose read fails in a way asking again cannot
# change, keeps its claim; any other ending releases it.
def _all_grants_held(lacking, can, bindings):
    lacking()


def _gap_warned(lacking, can, bindings):
    lacking(DELETE_ACTION)
    bindings.return_value = derived_keys(STORAGE_DIR_DELETED)


def _gap_not_needed(lacking, can, bindings):
    lacking(DELETE_ACTION)
    bindings.return_value = NON_STORAGE_KEYS


def _permanent_read_error(lacking, can, bindings):
    lacking(DELETE_ACTION)
    bindings.side_effect = ManagementApiReadError("HTTP 401")


def _transient_read_error(lacking, can, bindings):
    lacking(DELETE_ACTION)
    bindings.side_effect = _TransientReadError("timed out")


def _other_read_exception(lacking, can, bindings):
    lacking(DELETE_ACTION)
    bindings.side_effect = RuntimeError("unexpected")


def _permissions_service_failure(lacking, can, bindings):
    lacking()
    can.side_effect = RuntimeError("permissions service down")


_KEEPING_ENDINGS = [
    pytest.param(_all_grants_held, id="every_grant_held"),
    pytest.param(_gap_warned, id="gap_warned"),
    pytest.param(_gap_not_needed, id="gap_not_needed"),
    pytest.param(_permanent_read_error, id="permanent_read_error"),
]

_RELEASING_ENDINGS = [
    pytest.param(_transient_read_error, id="transient_read_error"),
    pytest.param(_other_read_exception, id="other_exception"),
    pytest.param(_permissions_service_failure, id="permissions_service_failure"),
]


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on", "permissions_on")
class TestCheckStorageGrantsKeepsOrReleasesItsClaim:
    """
    Whether the next connect for the pair, inside the TTL, runs the check
    again. A permissions call is the first thing a check that runs makes.
    """

    @pytest.fixture
    def first_check(self, dedup, can, lacking, bindings, metrics):
        async def _run(ending):
            ending(lacking, can, bindings)
            await check()
            can.side_effect = None
            can.return_value = True
            can.reset_mock()

        return _run

    @pytest.mark.parametrize("ending", _KEEPING_ENDINGS)
    async def test_a_settled_check_keeps_its_claim(self, first_check, can, ending):
        await first_check(ending)

        await check()

        can.assert_not_called()

    @pytest.mark.parametrize("ending", _RELEASING_ENDINGS)
    async def test_an_unsettled_check_releases_its_claim(
        self, first_check, can, ending
    ):
        await first_check(ending)

        await check()

        can.assert_called()

    async def test_a_cancelled_check_releases_its_claim(
        self, dedup, can, bindings, metrics
    ):
        can.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await check()
        can.side_effect = None
        can.reset_mock()

        await check()

        can.assert_called()

    async def test_a_released_claim_leaves_no_entry(
        self, dedup, can, bindings, metrics
    ):
        can.side_effect = RuntimeError("permissions service down")

        await check()

        assert len(dedup) == 0


# The real per-event decision, captured before the autouse ``before_each``
# fixture in ``tests/conftest.py`` replaces it for each test.
_REAL_CAN_CONSUME_DURABLE_QUEUE_EVENT = permissions.can_consume_durable_queue_event


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on", "permissions_on", "dedup")
class TestCheckStorageGrantsAsksAsThePerEventCheckDoes:
    """
    The check asks ``permissions_client.can`` for each storage action exactly
    as the per-event check asks for an event of a type mapped to it, positional
    and keyword arguments alike. Both go through
    ``permissions.can_consume_durable_storage_action``, so the answer matches
    the decision (and is cached for it); this end-to-end comparison still fails
    if either stops going through it, or if a resource is added to one call.
    """

    @pytest.mark.parametrize("event_type", STORAGE_EVENTS)
    async def test_the_checks_call_for_a_types_action_is_the_decisions_call(
        self, can, bindings, metrics, event_type
    ):
        await check()
        check_calls = list(can.await_args_list)
        can.reset_mock()

        await _REAL_CAN_CONSUME_DURABLE_QUEUE_EVENT(
            {"event_type": event_type, "resource_id": f"{FOLDER}scene.usd"}
        )

        (decision_call,) = can.await_args_list
        assert decision_call in check_calls

    async def test_the_check_asks_through_the_shared_helper(
        self, bindings, metrics, mocker
    ):
        # The per-event check goes through the same helper; see
        # TestCanConsumeDurableStorageAction in
        # permissions/test_durable_denial_cause.py.
        helper = mocker.patch.object(
            permissions, "can_consume_durable_storage_action", return_value=True
        )

        await check()

        assert sorted(c.args for c in helper.await_args_list) == [
            (CREATE_ACTION,),
            (DELETE_ACTION,),
        ]


class _AnsweringSession:
    """
    Stands in for the management API module's own session: every ``get``
    answers 200 with ``rows``, at once, and is counted.
    """

    def __init__(self, rows):
        self._body = json.dumps(rows).encode()
        self.requests = 0

    def get(self, _url, *, headers, ssl):
        self.requests += 1
        return self._Answer(self._body)

    class _Answer:
        def __init__(self, body):
            self._body = body

        async def __aenter__(self):
            body = self._body

            async def _read():
                return body

            return SimpleNamespace(status=200, read=_read)

        async def __aexit__(self, *_exc_info):
            return False


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on", "permissions_on")
class TestCheckStorageGrantsWaitsForAReadSlot:
    """
    A check takes one of the management API module's read slots before its
    bindings read. With every slot taken it waits -- with no time limit, and
    not inside the read's per-attempt bound -- and reads once one frees. The
    real reader runs here, over a stand-in session, with an attempt bound far
    shorter than the time the check is kept waiting.
    """

    ATTEMPT_TIMEOUT_S = 0.01
    QUEUED_FOR_S = 0.1
    WAIT_LIMIT_S = 2.0

    @pytest_asyncio.fixture
    async def slots(self):
        await management_api.close_session()
        slots = management_api.get_check_read_slots()
        for _ in range(management_api._MAX_CONNECTIONS):
            await slots.acquire()
        yield slots
        await management_api.close_session()

    @pytest.fixture
    def answering_session(self, mocker):
        rows = [
            {
                "source": "events",
                "destination": QUEUE_NAME,
                "destination_type": "queue",
                "routing_key": key,
                "arguments": {},
            }
            for key in derived_keys(STORAGE_DIR_DELETED, FilterType.STARTS_WITH_LAZY)
        ]
        session = _AnsweringSession(rows)
        mocker.patch.object(management_api, "get_session", return_value=session)
        mocker.patch.object(
            management_api, "_ATTEMPT_TIMEOUT_S", self.ATTEMPT_TIMEOUT_S
        )
        return session

    @pytest_asyncio.fixture
    async def queued_check(
        self, slots, answering_session, dedup, can, lacking, metrics, logs
    ):
        """
        A check that lacks the delete grant, started with every slot taken and
        left waiting for ``QUEUED_FOR_S`` -- many attempt bounds -- once it
        has asked for its grants.
        """
        lacking(DELETE_ACTION)
        task = asyncio.create_task(check())
        async with asyncio.timeout(self.WAIT_LIMIT_S):
            while can.await_count < 2:
                await asyncio.sleep(0)
        await asyncio.sleep(self.QUEUED_FOR_S)
        yield task
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _finish(self, task):
        async with asyncio.timeout(self.WAIT_LIMIT_S):
            await task

    async def test_does_not_read_while_every_slot_is_taken(
        self, queued_check, answering_session
    ):
        assert answering_session.requests == 0

    async def test_is_still_waiting_after_many_attempt_bounds(self, queued_check):
        assert queued_check.done() is False

    async def test_reads_once_a_slot_frees(
        self, queued_check, slots, answering_session
    ):
        slots.release()

        await self._finish(queued_check)

        assert answering_session.requests == 1

    async def test_warns_once_a_slot_frees(self, queued_check, slots, grant_gap_lines):
        slots.release()

        await self._finish(queued_check)

        assert [r.action for r in grant_gap_lines()] == [DELETE_ACTION]

    async def test_logs_no_retry_warning_from_the_reader(
        self, queued_check, slots, logs
    ):
        slots.release()

        await self._finish(queued_check)

        assert [
            r
            for r in logs.records
            if r.name == management_api.logger.name and r.levelno >= logging.WARNING
        ] == []

    async def test_a_cancellation_while_waiting_propagates(self, queued_check):
        queued_check.cancel()

        with pytest.raises(asyncio.CancelledError):
            await self._finish(queued_check)

    async def test_a_cancellation_while_waiting_releases_the_claim(
        self, queued_check, dedup
    ):
        queued_check.cancel()
        await asyncio.gather(queued_check, return_exceptions=True)

        assert len(dedup) == 0

    async def test_a_check_cancelled_while_waiting_never_reads(
        self, queued_check, slots, answering_session
    ):
        queued_check.cancel()
        await asyncio.gather(queued_check, return_exceptions=True)
        slots.release()
        await asyncio.sleep(0)

        assert answering_session.requests == 0

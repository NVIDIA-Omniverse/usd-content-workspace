# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for the sessions and read slots of ``app.lib.rabbitmq.management_api``:
which session a binding read goes through, the background checks' own session
and read slots, and that the reader itself takes no slot.

The tests of the check's own session and read slots (``TestGetSession``,
``TestGetSessionAcrossLoops``, ``TestCloseSession`` and
``TestGetCheckReadSlots``) use real aiohttp sessions and asyncio semaphores.
The read tests (``TestReadPoolSelection`` and ``TestTheReaderTakesNoSlot``)
replace the sessions with ``FakeSession``, a hand-written stand-in for the one
``aiohttp.ClientSession.get`` call the reader makes.
"""

import asyncio
import importlib.util

import aiohttp
import pytest
import pytest_asyncio
from notification_common.http_client.http_client import http_client

from app.lib.rabbitmq import management_api
from app.lib.rabbitmq.management_api import read_queue_binding_keys
from tests.app.lib.rabbitmq.management_api.fakes import KEY_A, QUEUE_NAME, ok, row


@pytest.mark.asyncio
class TestReadPoolSelection:
    """
    The background checks read through ``management_api``'s own session
    (``dedicated_pool=True``); UpdateDurableQueue, which passes nothing, reads
    through the service's shared one.
    """

    async def test_a_dedicated_read_goes_through_the_modules_own_session(
        self, session, dedicated_session
    ):
        session(ok([]))
        own = dedicated_session(ok([]))

        await read_queue_binding_keys(QUEUE_NAME, dedicated_pool=True)

        assert len(own.requests) == 1

    async def test_a_dedicated_read_leaves_the_shared_session_alone(
        self, session, dedicated_session
    ):
        shared = session(ok([]))
        dedicated_session(ok([]))

        await read_queue_binding_keys(QUEUE_NAME, dedicated_pool=True)

        assert shared.requests == []

    async def test_a_dedicated_read_does_not_need_the_shared_client_open(
        self, dedicated_session, mocker
    ):
        mocker.patch.object(http_client, "session", None)
        dedicated_session(ok([row(KEY_A)]))

        assert await read_queue_binding_keys(
            QUEUE_NAME, dedicated_pool=True
        ) == frozenset({KEY_A})

    async def test_a_default_read_goes_through_the_shared_session(self, session):
        shared = session(ok([]))

        await read_queue_binding_keys(QUEUE_NAME)

        assert len(shared.requests) == 1

    async def test_a_default_read_never_asks_for_the_modules_own_session(
        self, session, mocker
    ):
        session(ok([]))
        own = mocker.patch.object(management_api, "get_session")

        await read_queue_binding_keys(QUEUE_NAME)

        own.assert_not_called()


@pytest_asyncio.fixture
async def no_module_session():
    """Start and end the test with no module session open."""
    await management_api.close_session()
    yield
    await management_api.close_session()


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_module_session")
class TestGetSession:
    async def test_returns_an_aiohttp_session(self):
        assert isinstance(management_api.get_session(), aiohttp.ClientSession)

    async def test_the_connection_cap_is_eight(self):
        assert management_api._MAX_CONNECTIONS == 8

    async def test_caps_its_connections_at_the_module_limit(self):
        session = management_api.get_session()

        assert session.connector.limit == management_api._MAX_CONNECTIONS

    async def test_reuses_the_session_within_a_loop(self):
        first = management_api.get_session()

        assert management_api.get_session() is first

    async def test_replaces_a_closed_session(self):
        first = management_api.get_session()
        await first.close()

        assert management_api.get_session() is not first

    async def test_the_replacement_is_open(self):
        await management_api.get_session().close()

        assert management_api.get_session().closed is False


class TestGetSessionAcrossLoops:
    """
    A session is bound to the loop that made it, so one made in an earlier
    loop is replaced, not reused. Each ``asyncio.run`` is a fresh loop.
    """

    @pytest.fixture
    def sessions(self):
        made = []

        async def _get_and_keep():
            made.append(management_api.get_session())

        asyncio.run(_get_and_keep())
        asyncio.run(_get_and_keep())
        yield made
        asyncio.run(management_api.close_session())
        for session in made:
            # Closed outside its own (finished) loop, only so the test leaves
            # no unclosed-session warning behind.
            asyncio.run(session.close())

    def test_a_session_from_another_loop_is_replaced(self, sessions):
        first, second = sessions

        assert second is not first

    def test_close_drops_a_session_from_another_loop_without_closing_it(self, sessions):
        first, second = sessions

        asyncio.run(management_api.close_session())

        assert second.closed is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_module_session")
class TestCloseSession:
    async def test_closes_the_session(self):
        session = management_api.get_session()

        await management_api.close_session()

        assert session.closed is True

    async def test_a_second_close_does_not_raise(self):
        management_api.get_session()
        await management_api.close_session()

        await management_api.close_session()  # must not raise

    async def test_does_nothing_when_no_session_was_ever_created(self, mocker):
        made = mocker.spy(aiohttp, "ClientSession")

        await management_api.close_session()

        made.assert_not_called()

    async def test_a_read_after_close_gets_a_new_session(self):
        first = management_api.get_session()
        await management_api.close_session()

        assert management_api.get_session() is not first


class TestNoSessionAtImport:
    def test_importing_the_module_creates_no_session(self, mocker):
        # A session is bound to the loop that creates it, and there is no
        # loop at import. Executed as a fresh copy, so the module the rest of
        # the suite uses is untouched.
        made = mocker.spy(aiohttp, "ClientSession")

        _exec_fresh_copy()

        made.assert_not_called()

    def test_importing_the_module_creates_no_check_read_slots(self, mocker):
        # An asyncio semaphore is bound to one event loop, the same as a
        # session.
        made = mocker.spy(asyncio, "Semaphore")

        _exec_fresh_copy()

        made.assert_not_called()


def _exec_fresh_copy():
    """Execute a fresh copy of the module, leaving the suite's copy untouched."""
    spec = importlib.util.spec_from_file_location(
        "management_api_fresh_copy", management_api.__file__
    )
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_module_session")
class TestGetCheckReadSlots:
    """
    The slots a connect-time check takes before its bindings read: as many as
    the dedicated session's connection limit, so a check holding one never
    waits for a connection.
    """

    @staticmethod
    async def _take(slots, count):
        for _ in range(count):
            await slots.acquire()

    async def test_returns_an_asyncio_semaphore(self):
        assert isinstance(management_api.get_check_read_slots(), asyncio.Semaphore)

    async def test_holds_one_slot_fewer_than_the_cap_free(self):
        slots = management_api.get_check_read_slots()

        await self._take(slots, management_api._MAX_CONNECTIONS - 1)

        assert slots.locked() is False

    async def test_is_full_once_the_cap_is_taken(self):
        slots = management_api.get_check_read_slots()

        await self._take(slots, management_api._MAX_CONNECTIONS)

        assert slots.locked() is True

    async def test_as_many_slots_as_the_sessions_connection_limit(self):
        slots = management_api.get_check_read_slots()

        await self._take(slots, management_api.get_session().connector.limit)

        assert slots.locked() is True

    async def test_reuses_the_slots_within_a_loop(self):
        first = management_api.get_check_read_slots()

        assert management_api.get_check_read_slots() is first

    async def test_close_session_drops_the_slots_with_the_session(self):
        management_api.get_session()
        first = management_api.get_check_read_slots()

        await management_api.close_session()

        assert management_api.get_check_read_slots() is not first

    async def test_close_session_drops_the_slots_when_no_session_was_made(self):
        # The fixture leaves no session, so this close has none to close.
        first = management_api.get_check_read_slots()

        await management_api.close_session()

        assert management_api.get_check_read_slots() is not first


class TestGetCheckReadSlotsAcrossLoops:
    """
    An asyncio semaphore belongs to one event loop, so each loop -- each
    test's own loop, here each ``asyncio.run`` -- gets new slots.
    """

    def test_slots_from_another_loop_are_replaced(self):
        made = []

        async def _get_and_keep():
            made.append(management_api.get_check_read_slots())

        asyncio.run(_get_and_keep())
        asyncio.run(_get_and_keep())
        asyncio.run(management_api.close_session())

        first, second = made
        assert second is not first


@pytest.mark.asyncio
class TestTheReaderTakesNoSlot:
    """
    Only the background checks take a slot, each around its own read; the reader
    itself never does, so UpdateDurableQueue's reads never wait for one.
    """

    @pytest.mark.parametrize("dedicated_pool", [False, True])
    async def test_a_read_never_asks_for_a_slot(
        self, session, dedicated_session, mocker, dedicated_pool
    ):
        session(ok([]))
        dedicated_session(ok([]))
        slots = mocker.patch.object(management_api, "get_check_read_slots")

        await read_queue_binding_keys(QUEUE_NAME, dedicated_pool=dedicated_pool)

        slots.assert_not_called()

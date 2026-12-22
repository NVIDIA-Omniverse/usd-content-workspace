# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
A ``ManageDeadLetteredEvents`` session's access records, end to end.

The opening record names no queue, and lists only the action and tag of any
REPLAY or DISCARD the opening message carries. Each later message carrying a
REPLAY or DISCARD writes one request-message record at its stream position,
listing each action with what identifies its dead letter, read before the
action settles it. A reconnect token embedded in an origin queue name is
redacted, and nothing is decoded for a record while records are off.
"""

import pytest
import pytest_asyncio
from notification_common.config.common_settings import common_settings

from app.lib.observability.access_log_params import MAX_LISTED_DEAD_LETTER_ACTIONS
from app.lib.queue_names import redact_queue_name
from app.lib.rabbitmq import dead_letter_consumer as dead_letter_consumer_module
from app.lib.rabbitmq.dead_letter import decode_dead_lettered_message
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ManageDeadLetteredEventsRequest,
)
from tests.app.lib.observability.access_log_hooks.calls import (
    ACTION,
    DEAD_LETTER_EVENT_TYPE,
    DEAD_LETTER_ORIGIN_QUEUE,
    DEAD_LETTER_RESOURCE_ID,
    actions,
    dead_letter,
    indexed,
    message_records,
    params,
)
from tests.fixtures.reconnect_token import NON_DURABLE_QUEUE_NAME, RECONNECT_TOKEN

#: The delivery tags of the dead letters a test holds.
FIRST_TAG = 1
SECOND_TAG = 2
THIRD_TAG = 3

#: A tag the session does not hold.
UNKNOWN_TAG = 99

#: A request message carrying no action.
EMPTY = ManageDeadLetteredEventsRequest()


def _details(tag: int, action: str = "ACTION_DISCARD") -> dict:
    """An action entry for a held, decodable dead letter built by default."""
    return {
        "action": action,
        "delivery_tag": tag,
        "origin_queue": DEAD_LETTER_ORIGIN_QUEUE,
        "event_type": DEAD_LETTER_EVENT_TYPE,
        "resource_id": DEAD_LETTER_RESOURCE_ID,
    }


async def _session_records(session, access_records, *requests) -> list[dict]:
    """Run a session of ``requests``; return its records, the closing included."""
    await session.run(*requests)
    return await access_records.wait_for(2)


@pytest.mark.asyncio
class TestDeadLetterSessionOpening:
    """The opening record names no queue, and the opening message's actions."""

    async def test_a_normal_opening_records_no_params(
        self, dead_letter_session, access_records
    ):
        records = await _session_records(dead_letter_session, access_records, EMPTY)

        assert params(records[0]) == {}

    async def test_an_opening_discard_lists_its_action_and_tag(
        self, dead_letter_session, access_records
    ):
        dead_letter_session.hold(dead_letter(FIRST_TAG))

        records = await _session_records(
            dead_letter_session,
            access_records,
            actions((ACTION.ACTION_DISCARD, FIRST_TAG)),
        )

        assert params(records[0]) == {
            "actions": [{"action": "ACTION_DISCARD", "delivery_tag": FIRST_TAG}],
            "action_count": 1,
        }

    async def test_an_opening_discard_writes_no_second_record_at_index_0(
        self, dead_letter_session, access_records
    ):
        dead_letter_session.hold(dead_letter(FIRST_TAG))

        records = await _session_records(
            dead_letter_session,
            access_records,
            actions((ACTION.ACTION_DISCARD, FIRST_TAG)),
        )

        assert [r["request"]["index"] for r in indexed(records)] == [0]


@pytest.fixture
def held_session(dead_letter_session):
    """A session holding three decodable dead letters."""
    for tag in (FIRST_TAG, SECOND_TAG, THIRD_TAG):
        dead_letter_session.hold(dead_letter(tag))
    return dead_letter_session


@pytest.mark.asyncio
class TestDeadLetterActionRecords:
    """
    One record per later message holding a REPLAY or DISCARD, at that
    message's stream position; a LEAVE-only or empty message leaves a gap.
    """

    @pytest_asyncio.fixture
    async def records(self, held_session, access_records):
        return await _session_records(
            held_session,
            access_records,
            EMPTY,
            actions((ACTION.ACTION_DISCARD, FIRST_TAG)),
            actions((ACTION.ACTION_LEAVE, SECOND_TAG)),
            EMPTY,
            actions((ACTION.ACTION_REPLAY, THIRD_TAG)),
        )

    async def test_each_acting_message_writes_one_record_at_its_position(self, records):
        assert [r["request"]["index"] for r in message_records(records)] == [1, 4]

    async def test_a_discard_carries_what_identifies_its_dead_letter(self, records):
        # The DISCARD settles the dead letter and evicts its tag, so the
        # details prove the record is built before the action runs.
        assert params(message_records(records)[0]) == {
            "actions": [_details(FIRST_TAG)],
            "action_count": 1,
        }

    async def test_a_replay_carries_what_identifies_its_dead_letter(self, records):
        assert params(message_records(records)[1]) == {
            "actions": [_details(THIRD_TAG, "ACTION_REPLAY")],
            "action_count": 1,
        }

    async def test_the_session_writes_no_other_record(self, records, access_records):
        # Guards the gap check above: every record is the opening, one of the
        # two message records, or the closing one.
        assert len(access_records.accesses) == 4

    async def test_a_leave_in_the_same_message_is_not_listed(
        self, held_session, access_records
    ):
        records = await _session_records(
            held_session,
            access_records,
            EMPTY,
            actions(
                (ACTION.ACTION_LEAVE, SECOND_TAG),
                (ACTION.ACTION_DISCARD, FIRST_TAG),
            ),
        )

        assert params(message_records(records)[0]) == {
            "actions": [_details(FIRST_TAG)],
            "action_count": 1,
        }


@pytest.mark.asyncio
class TestDeadLetterActionDetails:
    """What an action's entry carries, by what the session holds under its tag."""

    async def _entry(self, session, access_records, tag: int) -> dict:
        records = await _session_records(
            session, access_records, EMPTY, actions((ACTION.ACTION_DISCARD, tag))
        )
        [entry] = params(message_records(records)[0])["actions"]
        return entry

    async def test_a_non_durable_origin_queue_is_recorded_redacted(
        self, dead_letter_session, access_records
    ):
        dead_letter_session.hold(dead_letter(FIRST_TAG, NON_DURABLE_QUEUE_NAME))

        entry = await self._entry(dead_letter_session, access_records, FIRST_TAG)

        assert entry["origin_queue"] == redact_queue_name(NON_DURABLE_QUEUE_NAME)

    async def test_the_redacted_name_keeps_the_non_durable_shape(
        self, dead_letter_session, access_records
    ):
        dead_letter_session.hold(dead_letter(FIRST_TAG, NON_DURABLE_QUEUE_NAME))

        entry = await self._entry(dead_letter_session, access_records, FIRST_TAG)

        assert entry["origin_queue"].startswith("event-queue:sha256-")

    async def test_the_token_appears_in_no_record(
        self, dead_letter_session, access_records
    ):
        dead_letter_session.hold(dead_letter(FIRST_TAG, NON_DURABLE_QUEUE_NAME))

        await self._entry(dead_letter_session, access_records, FIRST_TAG)

        assert RECONNECT_TOKEN not in access_records.text()

    async def test_an_undecodable_dead_letter_records_its_origin_queue_only(
        self, dead_letter_session, access_records
    ):
        dead_letter_session.hold(dead_letter(FIRST_TAG, body=b"not json"))

        entry = await self._entry(dead_letter_session, access_records, FIRST_TAG)

        assert entry == {
            "action": "ACTION_DISCARD",
            "delivery_tag": FIRST_TAG,
            "origin_queue": DEAD_LETTER_ORIGIN_QUEUE,
        }

    async def test_an_unknown_tag_records_its_action_and_tag_only(
        self, dead_letter_session, access_records
    ):
        entry = await self._entry(dead_letter_session, access_records, UNKNOWN_TAG)

        assert entry == {"action": "ACTION_DISCARD", "delivery_tag": UNKNOWN_TAG}

    async def test_a_long_message_lists_the_cap_and_counts_all(
        self, dead_letter_session, access_records
    ):
        count = MAX_LISTED_DEAD_LETTER_ACTIONS + 1
        message = actions(*((ACTION.ACTION_DISCARD, 100 + i) for i in range(count)))

        records = await _session_records(
            dead_letter_session, access_records, EMPTY, message
        )

        recorded = params(message_records(records)[0])
        assert (len(recorded["actions"]), recorded["action_count"]) == (
            MAX_LISTED_DEAD_LETTER_ACTIONS,
            count,
        )


@pytest.mark.asyncio
class TestDeadLetterActionRecordGating:
    """While access records are off, nothing is decoded for a record."""

    @pytest.fixture
    def decode(self, mocker):
        return mocker.patch.object(
            dead_letter_consumer_module,
            "decode_dead_lettered_message",
            side_effect=decode_dead_lettered_message,
        )

    async def _discard_after_opening(self, session) -> None:
        session.hold(dead_letter(FIRST_TAG))
        await session.run(EMPTY, actions((ACTION.ACTION_DISCARD, FIRST_TAG)))

    async def test_records_off_decode_nothing(
        self, dead_letter_session, access_records, mocker, decode
    ):
        mocker.patch.object(common_settings, "access_log_enabled", False)

        await self._discard_after_opening(dead_letter_session)

        decode.assert_not_called()

    async def test_records_on_decode_the_held_dead_letter(
        self, dead_letter_session, access_records, decode
    ):
        # Guards the check above: the decode stand-in sees the action path.
        await self._discard_after_opening(dead_letter_session)

        decode.assert_called_once()

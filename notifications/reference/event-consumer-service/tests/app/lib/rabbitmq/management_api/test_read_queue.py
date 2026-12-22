# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for ``read_queue`` in ``app.lib.rabbitmq.management_api``, the
single-attempt queue read the dead-letter browse session's delivery-limit
check uses: the request it makes and the result it returns.

The read tests replace the HTTP session with ``FakeSession``, a hand-written
stand-in for the one ``aiohttp.ClientSession.get`` call the reader makes: it
records each request and answers from a script of outcomes, one per attempt.
The settings the reader reads (management URL and credential, AMQP URI) are
patched on the live settings object by the package's autouse
``management_settings`` fixture.
"""

import asyncio
import base64
import logging

import aiohttp
import pytest
from notification_common.http_client.http_client import http_client

from app.lib.rabbitmq import management_api
from app.lib.rabbitmq.management_api import ManagementApiReadError
from tests.app.lib.rabbitmq.management_api.fakes import (
    AMQP_URI,
    DEAD_LETTER_QUEUE,
    MANAGEMENT_PASSWORD,
    MANAGEMENT_URL,
    MANAGEMENT_USERNAME,
    NOT_RETRIED_STATUSES,
    QUEUE_NAME,
    RETRIED_FAULTS,
    answer,
    ok,
)

# The description the management API gives of a queue: an object, of which
# the dead-letter check reads two fields.
QUEUE_DESCRIPTION = {
    "name": DEAD_LETTER_QUEUE,
    "vhost": "/",
    "arguments": {"x-queue-type": "quorum"},
    "effective_policy_definition": {"delivery-limit": 1000000000},
}

# Bounds a `read_queue` test that waits on the per-attempt timeout. The read
# ends in well under a second; this only turns a hang into a failure.
READ_QUEUE_HANG_GUARD_S = 30.0


@pytest.mark.asyncio
class TestReadQueueRequest:
    """What ``read_queue`` asks the management API for, and through which pool."""

    @pytest.mark.parametrize(
        "amqp_uri, queue_name, expected_path",
        [
            pytest.param(
                AMQP_URI,
                DEAD_LETTER_QUEUE,
                "/api/queues/%2F/events.dlq",
                id="default-vhost",
            ),
            pytest.param(
                f"{AMQP_URI}/notifications",
                DEAD_LETTER_QUEUE,
                "/api/queues/notifications/events.dlq",
                id="named-vhost",
            ),
            pytest.param(
                AMQP_URI,
                QUEUE_NAME,
                "/api/queues/%2F/event-queue%3Amy-queue",
                id="encoded-name",
            ),
        ],
    )
    async def test_asks_for_the_queue_on_the_service_vhost(
        self,
        dedicated_session,
        management_settings,
        mocker,
        amqp_uri,
        queue_name,
        expected_path,
    ):
        mocker.patch.object(management_settings, "rabbitmq_uri", amqp_uri)
        own = dedicated_session(ok(QUEUE_DESCRIPTION))

        await management_api.read_queue(queue_name)

        assert own.requests[0].url == f"{MANAGEMENT_URL}{expected_path}"

    async def test_keeps_a_base_path_prefix(
        self, dedicated_session, management_settings, mocker
    ):
        mocker.patch.object(
            management_settings, "rabbitmq_management_url", f" {MANAGEMENT_URL}/mq/ "
        )
        own = dedicated_session(ok(QUEUE_DESCRIPTION))

        await management_api.read_queue(DEAD_LETTER_QUEUE)

        assert own.requests[0].url == (f"{MANAGEMENT_URL}/mq/api/queues/%2F/events.dlq")

    async def test_authenticates_with_basic_auth_from_the_settings(
        self, dedicated_session
    ):
        own = dedicated_session(ok(QUEUE_DESCRIPTION))

        await management_api.read_queue(DEAD_LETTER_QUEUE)

        encoded = own.requests[0].headers["Authorization"].removeprefix("Basic ")
        assert base64.b64decode(encoded).decode() == (
            f"{MANAGEMENT_USERNAME}:{MANAGEMENT_PASSWORD}"
        )

    async def test_reads_through_the_modules_own_session(self, dedicated_session):
        own = dedicated_session(ok(QUEUE_DESCRIPTION))

        await management_api.read_queue(DEAD_LETTER_QUEUE)

        assert len(own.requests) == 1

    async def test_leaves_the_shared_session_alone(self, session, dedicated_session):
        shared = session(ok(QUEUE_DESCRIPTION))
        dedicated_session(ok(QUEUE_DESCRIPTION))

        await management_api.read_queue(DEAD_LETTER_QUEUE)

        assert shared.requests == []

    async def test_does_not_need_the_shared_client_open(
        self, dedicated_session, mocker
    ):
        mocker.patch.object(http_client, "session", None)
        dedicated_session(ok(QUEUE_DESCRIPTION))

        assert await management_api.read_queue(DEAD_LETTER_QUEUE) == QUEUE_DESCRIPTION

    async def test_takes_no_slot_itself(self, dedicated_session, mocker):
        # Its caller takes the slot, around the read.
        dedicated_session(ok(QUEUE_DESCRIPTION))
        slots = mocker.patch.object(management_api, "get_check_read_slots")

        await management_api.read_queue(DEAD_LETTER_QUEUE)

        slots.assert_not_called()

    async def test_an_unparseable_amqp_uri_sends_no_request(
        self, dedicated_session, management_settings, mocker
    ):
        mocker.patch.object(
            management_settings, "rabbitmq_uri", "amqp://svc:amqp-s3cret@[broker"
        )
        own = dedicated_session(ok(QUEUE_DESCRIPTION))

        with pytest.raises(ManagementApiReadError):
            await management_api.read_queue(DEAD_LETTER_QUEUE)

        assert own.requests == []


@pytest.mark.asyncio
class TestReadQueueResult:
    """``read_queue`` returns the whole description, or raises one error type."""

    @pytest.fixture(autouse=True)
    def short_attempt_timeout(self, mocker):
        mocker.patch.object(management_api, "_ATTEMPT_TIMEOUT_S", 0.05)

    @staticmethod
    async def _read_error() -> ManagementApiReadError:
        with pytest.raises(ManagementApiReadError) as raised:
            async with asyncio.timeout(READ_QUEUE_HANG_GUARD_S):
                await management_api.read_queue(DEAD_LETTER_QUEUE)
        return raised.value

    async def test_returns_the_queues_description(self, dedicated_session):
        dedicated_session(ok(QUEUE_DESCRIPTION))

        assert await management_api.read_queue(DEAD_LETTER_QUEUE) == QUEUE_DESCRIPTION

    @pytest.mark.parametrize("fault", RETRIED_FAULTS)
    async def test_makes_one_attempt_where_the_bindings_read_retries(
        self, dedicated_session, fault
    ):
        own = dedicated_session(fault, ok(QUEUE_DESCRIPTION))

        with pytest.raises(ManagementApiReadError):
            async with asyncio.timeout(READ_QUEUE_HANG_GUARD_S):
                await management_api.read_queue(DEAD_LETTER_QUEUE)

        assert len(own.requests) == 1

    @pytest.mark.parametrize("fault", RETRIED_FAULTS)
    async def test_a_fault_another_attempt_might_not_repeat_is_transient(
        self, dedicated_session, fault
    ):
        dedicated_session(fault)

        assert (await self._read_error()).transient is True

    @pytest.mark.parametrize("status", [*NOT_RETRIED_STATUSES, 400])
    async def test_another_status_is_a_permanent_read_error(
        self, dedicated_session, status
    ):
        dedicated_session(answer(status))

        assert (await self._read_error()).transient is False

    @pytest.mark.parametrize("status", [*NOT_RETRIED_STATUSES, 400, 503])
    async def test_the_error_names_the_status(self, dedicated_session, status):
        dedicated_session(answer(status))

        assert f"HTTP {status}" in str(await self._read_error())

    @pytest.mark.parametrize(
        "body, fragment",
        [
            (b"<html>proxy login</html>", "not JSON"),
            (b"[]", "not a JSON object"),
            (b'"events.dlq"', "not a JSON object"),
        ],
        ids=["not_json", "a_list", "a_string"],
    )
    async def test_a_200_with_an_unusable_body_is_a_read_error(
        self, dedicated_session, body, fragment
    ):
        dedicated_session(answer(200, body))

        assert fragment in str(await self._read_error())

    async def test_a_transport_error_is_named_by_its_class_only(
        self, dedicated_session
    ):
        leaky = aiohttp.ClientConnectionError(
            "cannot connect to http://user:url-s3cret@broker.example.com:15672"
        )
        dedicated_session(leaky)

        assert "url-s3cret" not in str(await self._read_error())

    @pytest.mark.parametrize(
        "outcome",
        [answer(404), answer(503), aiohttp.ClientConnectionError("reset")],
        ids=["404", "503", "dropped"],
    )
    async def test_logs_nothing_on_a_failure(self, dedicated_session, caplog, outcome):
        # Its caller logs the failure, at DEBUG.
        dedicated_session(outcome)

        with caplog.at_level(logging.DEBUG, logger=management_api.logger.name):
            await self._read_error()

        assert caplog.records == []

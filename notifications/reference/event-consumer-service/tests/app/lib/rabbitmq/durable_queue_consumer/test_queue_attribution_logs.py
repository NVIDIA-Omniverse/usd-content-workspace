# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import uuid

import aio_pika
import pytest
import pytest_asyncio
from notification_common.auth import principal_id as principal_id_module
from notification_common.errors.errors import AuthenticationError

from app.lib.rabbitmq import durable_queue_consumer as dqc_module
from tests.app.lib.rabbitmq.durable_queue_consumer.samples import (
    ATTACHED_LOG_PREFIX,
    CREATED_LOG_PREFIX,
)

#: The real principal resolver, captured at import time. The suite's autouse
#: ``mock_principal_id`` fixture replaces the module attribute for every
#: test, and the authentication-disabled case below needs the genuine
#: "authentication off -> None" behaviour rather than a stand-in for it.
_REAL_PRINCIPAL_ID = principal_id_module.principal_id


@pytest.mark.asyncio
class TestResolvePrincipal:
    """
    Naming the caller, whose principal the create log line reports.

    ``create_queue`` calls this before the permissions round trip and before
    any broker work, so the one thing that can fail here -- producing that
    name -- fails as a pre-flight 401 with no side effects rather than after
    the queue has been declared and bound.
    """

    @pytest.fixture
    def authentication_on(self, authentication_enabled):
        authentication_enabled(True)

    @pytest.fixture
    def authentication_off(self, authentication_enabled):
        authentication_enabled(False)

    async def test_returns_the_principal_id_when_authentication_is_on(
        self, consumer, mock_principal, authentication_on
    ):
        assert await consumer._resolve_principal() == mock_principal

    async def test_reports_authn_disabled_when_authentication_is_off(
        self, consumer, authentication_off
    ):
        assert await consumer._resolve_principal() == "authn-disabled"

    async def test_does_not_resolve_a_principal_when_authentication_is_off(
        self, mocker, consumer, authentication_off
    ):
        resolve = mocker.patch.object(principal_id_module, "principal_id")

        await consumer._resolve_principal()

        resolve.assert_not_called()

    async def test_reports_authn_disabled_when_the_resolver_returns_none(
        self, mocker, consumer, authentication_on
    ):
        # A resolver that answers None would otherwise render as an empty
        # field an operator reads as a bug.
        mocker.patch.object(principal_id_module, "principal_id", return_value=None)

        assert await consumer._resolve_principal() == "authn-disabled"

    async def test_propagates_an_authentication_error(
        self, mocker, consumer, authentication_on
    ):
        mocker.patch.object(
            principal_id_module,
            "principal_id",
            side_effect=AuthenticationError("token expired"),
        )

        with pytest.raises(AuthenticationError):
            await consumer._resolve_principal()


#: The id a server-minted create lands on with uuid4 pinned, and the broker
#: name derived from it.
SERVER_MINTED_QUEUE_ID = "server-minted-id"
SERVER_MINTED_QUEUE_NAME = f"event-queue:{SERVER_MINTED_QUEUE_ID}"


@pytest.mark.asyncio
class TestLogQueueCreated:
    """
    Which principal created a durable queue is recorded, once, for the
    queue this call actually declared.

    Logging is the contract here, not a side effect: a broker queue name no
    longer carries anything about its creator, so this line is the only
    place the pair is written down. An operator looking at a queue in the
    broker finds who asked for it by searching the service logs for it. It
    must NOT appear on the ensure-exists path, where the queue belongs to
    whoever created it first -- a line there would name the wrong principal
    as the creator, which is worse than no line at all.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self, consumer):
        await consumer.connector.connect()

    @pytest.fixture
    def queue_created_logs(self, caplog):
        """
        Capture the module's own INFO records for one test.

        The level is raised on the module logger reached through the module
        attribute, so the record clears its originating logger regardless of
        where the root logger sits.
        """
        with caplog.at_level(logging.INFO, logger=dqc_module.logger.name):
            yield caplog

    @staticmethod
    def created_records(caplog):
        """The audit lines, isolated from every other record captured."""
        return [
            record
            for record in caplog.records
            if record.name == dqc_module.logger.name
            and record.getMessage().startswith(CREATED_LOG_PREFIX)
        ]

    @pytest.fixture
    def server_minted_create(
        self, mocker, consumer, mock_chan, mock_queue, mock_channel_context
    ):
        """Arrange a create with no supplied id, which always declares."""
        mocker.patch.object(uuid, "uuid4", return_value=SERVER_MINTED_QUEUE_ID)
        mock_queue.name = SERVER_MINTED_QUEUE_NAME
        mock_chan.declare_queue.return_value = mock_queue
        mocker.patch.object(consumer.connector, "get_exchange")

    @pytest.fixture
    def client_supplied_create(
        self,
        mocker,
        consumer,
        mock_chan,
        mock_queue,
        mock_temp_chan,
        mock_channel_context,
        mock_queue_id,
        mock_queue_name,
    ):
        """
        Arrange a create with a supplied id the broker does not yet hold.

        The passive probe misses (``ChannelClosed``), so this call declares
        the queue itself and is therefore a genuine creation, not an
        attachment to someone else's queue.
        """
        mock_temp_chan.declare_queue.side_effect = aio_pika.exceptions.ChannelClosed(
            0, "not found"
        )
        mock_queue.name = mock_queue_name
        mock_chan.declare_queue.return_value = mock_queue
        mocker.patch.object(consumer.connector, "get_exchange")

    async def test_logs_once_on_the_server_minted_path(
        self, consumer, filter_groups, server_minted_create, queue_created_logs
    ):
        await consumer.create_queue(filter_groups)

        assert len(self.created_records(queue_created_logs)) == 1

    async def test_names_the_queue_id(
        self, consumer, filter_groups, server_minted_create, queue_created_logs
    ):
        # The client-facing id, which is what a client reports in a support
        # request and what the operator searches on.
        await consumer.create_queue(filter_groups)

        message = self.created_records(queue_created_logs)[0].getMessage()
        assert f"id={SERVER_MINTED_QUEUE_ID}" in message

    async def test_names_the_broker_queue_name(
        self, consumer, filter_groups, server_minted_create, queue_created_logs
    ):
        # The other half of the correlation: the spelling the operator sees
        # in the broker's own queue listing.
        await consumer.create_queue(filter_groups)

        message = self.created_records(queue_created_logs)[0].getMessage()
        assert f"name={SERVER_MINTED_QUEUE_NAME}" in message

    async def test_names_the_principal(
        self,
        consumer,
        filter_groups,
        mock_principal,
        server_minted_create,
        queue_created_logs,
    ):
        await consumer.create_queue(filter_groups)

        message = self.created_records(queue_created_logs)[0].getMessage()
        assert f"principal={mock_principal}" in message

    async def test_logs_once_on_the_client_supplied_path(
        self,
        consumer,
        filter_groups,
        mock_queue_id,
        client_supplied_create,
        queue_created_logs,
    ):
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)

        assert len(self.created_records(queue_created_logs)) == 1

    async def test_names_the_client_supplied_queue_id(
        self,
        consumer,
        filter_groups,
        mock_queue_id,
        mock_queue_name,
        client_supplied_create,
        queue_created_logs,
    ):
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)

        message = self.created_records(queue_created_logs)[0].getMessage()
        assert f"id={mock_queue_id} name={mock_queue_name}" in message

    async def test_does_not_log_on_the_ensure_exists_path(
        self,
        consumer,
        filter_groups,
        mock_chan,
        mock_temp_chan,
        mock_channel_context,
        mock_queue_id,
        queue_created_logs,
    ):
        # The probe succeeds, so the queue already existed and this call
        # created nothing. Naming this caller as its creator would send an
        # operator after the wrong principal.
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)

        assert self.created_records(queue_created_logs) == []

    async def test_reports_authn_disabled_when_authentication_is_disabled(
        self,
        mocker,
        consumer,
        filter_groups,
        server_minted_create,
        queue_created_logs,
        authentication_enabled,
    ):
        # There is no principal to name on a tokenless deployment, which is
        # reported as such rather than as an empty field an operator would
        # read as a bug. The real resolver is put back so the None comes
        # from the authentication gate itself.
        mocker.patch.object(principal_id_module, "principal_id", _REAL_PRINCIPAL_ID)
        authentication_enabled(False)

        await consumer.create_queue(filter_groups)

        message = self.created_records(queue_created_logs)[0].getMessage()
        assert "principal=authn-disabled" in message


@pytest.mark.asyncio
class TestLogQueueAttached:
    """
    A create that attached to somebody else's queue says so.

    Queue ids are a deployment-wide namespace and ensure-exists is silent
    about it: the caller gets ``created: false`` and a working queue whether
    it is re-creating its own queue after a restart or has collided with
    another client's id. Only the service sees both sides, so this line is
    where an operator finds out that a queue has more than one principal
    creating against it. Logging is the contract here, not a side effect --
    it is the continuation, for every caller after the first, of the pairing
    ``_log_queue_created`` records for the first.

    It must NOT be confusable with the create line: a queue this call did
    not declare, reported as created, sends an operator after the wrong
    principal.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self, consumer):
        await consumer.connector.connect()

    @pytest.fixture
    def attach_logs(self, caplog):
        """
        Capture the module's own INFO records for one test.

        The level is raised on the module logger reached through the module
        attribute, so the record clears its originating logger regardless of
        where the root logger sits.
        """
        with caplog.at_level(logging.INFO, logger=dqc_module.logger.name):
            yield caplog

    @staticmethod
    def records_with_prefix(caplog, prefix):
        return [
            record
            for record in caplog.records
            if record.name == dqc_module.logger.name
            and record.getMessage().startswith(prefix)
        ]

    @pytest.fixture
    def attaching_create(
        self, mocker, consumer, mock_chan, mock_temp_chan, mock_channel_context
    ):
        """
        Arrange a create whose passive probe HITS.

        The probe succeeding is the whole ensure-exists branch: the queue
        already existed, so this call declares and binds nothing and returns
        ``created=False``.
        """
        mocker.patch.object(consumer.connector, "get_exchange")

    @pytest.fixture
    def declaring_create(
        self,
        mocker,
        consumer,
        mock_chan,
        mock_queue,
        mock_temp_chan,
        mock_channel_context,
        mock_queue_name,
    ):
        """Arrange a create whose passive probe MISSES, so it declares."""
        mock_temp_chan.declare_queue.side_effect = aio_pika.exceptions.ChannelClosed(
            0, "not found"
        )
        mock_queue.name = mock_queue_name
        mock_chan.declare_queue.return_value = mock_queue
        mocker.patch.object(consumer.connector, "get_exchange")

    async def test_the_attach_path_reports_it_created_nothing(
        self, consumer, filter_groups, mock_queue_id, attaching_create
    ):
        # Guards every assertion below: they are all about the branch this
        # return value identifies.
        _, created = await consumer.create_queue(filter_groups, queue_id=mock_queue_id)

        assert created is False

    async def test_logs_once_on_the_attach_path(
        self, consumer, filter_groups, mock_queue_id, attaching_create, attach_logs
    ):
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)

        assert len(self.records_with_prefix(attach_logs, ATTACHED_LOG_PREFIX)) == 1

    async def test_names_the_queue_id(
        self, consumer, filter_groups, mock_queue_id, attaching_create, attach_logs
    ):
        # The client-facing id, which is the only thing the two principals
        # collided on and the only thing an operator can search for.
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)

        message = self.records_with_prefix(attach_logs, ATTACHED_LOG_PREFIX)[
            0
        ].getMessage()
        assert f"id={mock_queue_id}" in message

    async def test_names_the_principal(
        self,
        consumer,
        filter_groups,
        mock_queue_id,
        mock_principal,
        attaching_create,
        attach_logs,
    ):
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)

        message = self.records_with_prefix(attach_logs, ATTACHED_LOG_PREFIX)[
            0
        ].getMessage()
        assert f"principal={mock_principal}" in message

    async def test_reports_authn_disabled_when_authentication_is_disabled(
        self,
        mocker,
        consumer,
        filter_groups,
        mock_queue_id,
        attaching_create,
        attach_logs,
        authentication_enabled,
    ):
        # Same rendering as the create line: there is no principal to name
        # on a tokenless deployment, reported as such rather than as an
        # empty field an operator would read as a bug. The real resolver is
        # put back so the None comes from the authentication gate itself.
        mocker.patch.object(principal_id_module, "principal_id", _REAL_PRINCIPAL_ID)
        authentication_enabled(False)

        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)

        message = self.records_with_prefix(attach_logs, ATTACHED_LOG_PREFIX)[
            0
        ].getMessage()
        assert "principal=authn-disabled" in message

    async def test_the_attach_path_does_not_emit_the_created_line(
        self, consumer, filter_groups, mock_queue_id, attaching_create, attach_logs
    ):
        # The two lines are alternatives, not a pair: an operator reading
        # "created" for a queue this caller merely attached to would go
        # looking for the wrong principal.
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)

        assert self.records_with_prefix(attach_logs, CREATED_LOG_PREFIX) == []

    async def test_the_declaring_path_does_not_emit_the_attached_line(
        self, consumer, filter_groups, mock_queue_id, declaring_create, attach_logs
    ):
        # The other half. This caller IS the creator, and saying it
        # attached to a queue somebody else made is the same error the
        # other way round.
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)

        assert self.records_with_prefix(attach_logs, ATTACHED_LOG_PREFIX) == []

    async def test_the_server_minted_path_does_not_emit_the_attached_line(
        self, mocker, consumer, filter_groups, mock_chan, mock_queue, attach_logs
    ):
        # A server-minted uuid4 has nothing to collide with, and that path
        # never reaches the probe at all.
        mocker.patch.object(uuid, "uuid4", return_value=SERVER_MINTED_QUEUE_ID)
        mock_queue.name = SERVER_MINTED_QUEUE_NAME
        mock_chan.declare_queue.return_value = mock_queue
        mocker.patch.object(consumer.connector, "get_exchange")

        await consumer.create_queue(filter_groups)

        assert self.records_with_prefix(attach_logs, ATTACHED_LOG_PREFIX) == []

    async def test_the_line_is_emitted_at_info(
        self, consumer, filter_groups, mock_queue_id, attaching_create, attach_logs
    ):
        # An operator finds this by reading ordinary service logs, so it
        # cannot sit below the level a production deployment ships at.
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)

        record = self.records_with_prefix(attach_logs, ATTACHED_LOG_PREFIX)[0]
        assert record.levelno == logging.INFO

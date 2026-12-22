# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for ``read_queue_binding_keys`` in ``app.lib.rabbitmq.management_api``,
the reader UpdateDurableQueue and the durable connect-time check use to learn
which bindings a durable queue holds: the request it makes, the TLS context it
reads over, and the result it returns.

The read tests replace the HTTP session with ``FakeSession``, a hand-written
stand-in for the one ``aiohttp.ClientSession.get`` call the reader makes: it
records each request and answers from a script of outcomes, one per attempt.
The settings the reader reads (management URL and credential, AMQP URI) are
patched on the live settings object by the package's autouse
``management_settings`` fixture.

The live-broker arm, which reads a real management API, is
``tests/integration_tests/rabbitmq/test_update_durable_queue_bindings.py``.
"""

import base64
import logging
import ssl

import certifi
import pytest
from notification_common.header_forwarding import use_forwarded_headers
from notification_common.http_client.http_client import http_client
from opentelemetry import trace

from app.lib.rabbitmq import management_api
from app.lib.rabbitmq.management_api import (
    ManagementApiReadError,
    read_queue_binding_keys,
)
from tests.app.lib.rabbitmq.management_api.fakes import (
    AMQP_URI,
    DEFAULT_VHOST_BINDINGS_URL,
    KEY_A,
    KEY_B,
    MANAGEMENT_PASSWORD,
    MANAGEMENT_URL,
    MANAGEMENT_USERNAME,
    OTHER_QUEUE_NAME,
    QUEUE_NAME,
    answer,
    ok,
    row,
)


@pytest.mark.asyncio
class TestReadQueueBindingKeysRequest:
    """What the reader asks the management API for, and how."""

    @pytest.mark.parametrize(
        "amqp_uri, vhost_segment",
        [
            pytest.param(AMQP_URI, "%2F", id="default-vhost"),
            pytest.param(f"{AMQP_URI}/%2Fprod", "%2Fprod", id="slash-prod"),
            pytest.param(f"{AMQP_URI}/notifications", "notifications", id="named"),
        ],
    )
    async def test_asks_for_the_events_bindings_on_the_service_vhost(
        self, session, management_settings, mocker, amqp_uri, vhost_segment
    ):
        mocker.patch.object(management_settings, "rabbitmq_uri", amqp_uri)
        fake = session(ok([]))

        await read_queue_binding_keys(QUEUE_NAME)

        assert fake.requests[0].url == (
            f"{MANAGEMENT_URL}/api/bindings/{vhost_segment}/e/events/q/"
            "event-queue%3Amy-queue"
        )

    @pytest.mark.parametrize(
        "base_url",
        [
            pytest.param("https://broker.example.com/rabbitmq", id="path-prefix"),
            pytest.param("https://broker.example.com/rabbitmq/", id="trailing-slash"),
        ],
    )
    async def test_keeps_a_base_path_prefix(
        self, session, management_settings, mocker, base_url
    ):
        mocker.patch.object(management_settings, "rabbitmq_management_url", base_url)
        fake = session(ok([]))

        await read_queue_binding_keys(QUEUE_NAME)

        assert fake.requests[0].url == (
            "https://broker.example.com/rabbitmq/api/bindings/%2F/e/events/q/"
            "event-queue%3Amy-queue"
        )

    @pytest.mark.parametrize(
        "base_url",
        [
            pytest.param(f"  {MANAGEMENT_URL}  ", id="spaces"),
            pytest.param(f"\t{MANAGEMENT_URL}/\n", id="tab-and-newline"),
            pytest.param(f"\u00a0{MANAGEMENT_URL}/\u3000", id="unicode-spaces"),
        ],
    )
    async def test_ignores_whitespace_around_the_base_url(
        self, session, management_settings, mocker, base_url
    ):
        # The startup check strips the URL before judging it, so a URL it
        # accepted with whitespace around it is used as the check saw it.
        mocker.patch.object(management_settings, "rabbitmq_management_url", base_url)
        fake = session(ok([]))

        await read_queue_binding_keys(QUEUE_NAME)

        assert fake.requests[0].url == DEFAULT_VHOST_BINDINGS_URL

    async def test_authenticates_with_basic_auth_from_the_settings(self, session):
        fake = session(ok([]))

        await read_queue_binding_keys(QUEUE_NAME)

        token = base64.b64encode(
            f"{MANAGEMENT_USERNAME}:{MANAGEMENT_PASSWORD}".encode()
        ).decode()
        assert fake.requests[0].headers == {"Authorization": f"Basic {token}"}

    async def test_sends_no_forwarded_header_or_trace_context_while_serving(
        self, session, forwarded_header_names, recorded_spans
    ):
        # The management API is not an Omniverse service: a call made while a
        # request is served, with tracing on and a span current, sends only
        # its own credential.
        forwarded_header_names("x-request-id")
        fake = session(ok([]))

        with use_forwarded_headers({"x-request-id": "request-7f3a"}):
            with trace.get_tracer("test").start_as_current_span("serving"):
                await read_queue_binding_keys(QUEUE_NAME)

        assert list(fake.requests[0].headers) == ["Authorization"]

    async def test_verifies_tls_with_the_shared_context(self, session):
        fake = session(ok([]))

        await read_queue_binding_keys(QUEUE_NAME)

        assert fake.requests[0].ssl is management_api._tls_context()

    async def test_refuses_without_an_open_http_client(self, mocker):
        mocker.patch.object(http_client, "session", None)

        with pytest.raises(ManagementApiReadError, match="HTTP client is not open"):
            await read_queue_binding_keys(QUEUE_NAME)

    async def test_an_unparseable_amqp_uri_fails_as_a_read_error(
        self, session, management_settings, mocker
    ):
        mocker.patch.object(
            management_settings, "rabbitmq_uri", "amqp://svc:amqp-s3cret@[broker"
        )
        session(ok([]))

        with pytest.raises(ManagementApiReadError, match="AMQP URI is not a valid"):
            await read_queue_binding_keys(QUEUE_NAME)

    async def test_an_unparseable_amqp_uri_keeps_the_uri_out_of_the_error(
        self, session, management_settings, mocker
    ):
        # The URI carries the AMQP credential.
        mocker.patch.object(
            management_settings, "rabbitmq_uri", "amqp://svc:amqp-s3cret@[broker"
        )
        session(ok([]))

        with pytest.raises(ManagementApiReadError) as raised:
            await read_queue_binding_keys(QUEUE_NAME)

        assert "amqp-s3cret" not in str(raised.value)

    async def test_an_unparseable_amqp_uri_sends_no_request(
        self, session, management_settings, mocker
    ):
        mocker.patch.object(
            management_settings, "rabbitmq_uri", "amqp://svc:amqp-s3cret@[broker"
        )
        fake = session(ok([]))

        with pytest.raises(ManagementApiReadError):
            await read_queue_binding_keys(QUEUE_NAME)

        assert fake.requests == []


class TestTlsContext:
    """The management API's certificate is verified against certifi's bundle."""

    @pytest.fixture(autouse=True)
    def fresh_context(self):
        management_api._tls_context.cache_clear()
        yield
        management_api._tls_context.cache_clear()

    def test_loads_certifis_ca_bundle(self, mocker):
        create = mocker.patch.object(ssl, "create_default_context", autospec=True)

        management_api._tls_context()

        create.assert_called_once_with(cafile=certifi.where())

    def test_builds_the_context_once(self, mocker):
        create = mocker.patch.object(ssl, "create_default_context", autospec=True)

        management_api._tls_context()
        management_api._tls_context()

        create.assert_called_once()


@pytest.mark.asyncio
class TestReadQueueBindingKeysResult:
    """Which rows of the listing count as the queue's managed bindings."""

    async def test_returns_the_routing_keys_of_the_queues_events_bindings(
        self, session
    ):
        session(ok([row(KEY_A), row(KEY_B)]))

        assert await read_queue_binding_keys(QUEUE_NAME) == frozenset({KEY_A, KEY_B})

    async def test_returns_nothing_for_a_queue_with_no_bindings(self, session):
        session(ok([]))

        assert await read_queue_binding_keys(QUEUE_NAME) == frozenset()

    @pytest.mark.parametrize(
        "foreign_row",
        [
            pytest.param(row(KEY_B, source="amq.topic"), id="another-exchange"),
            pytest.param(row(KEY_B, source=""), id="default-exchange"),
            pytest.param(row(KEY_B, destination=OTHER_QUEUE_NAME), id="other-queue"),
            pytest.param(
                row(KEY_B, destination_type="exchange"), id="exchange-destination"
            ),
            pytest.param(row(KEY_B, arguments={"x-match": "all"}), id="arguments"),
        ],
    )
    async def test_leaves_out_a_binding_it_does_not_manage(self, session, foreign_row):
        session(ok([row(KEY_A), foreign_row]))

        assert await read_queue_binding_keys(QUEUE_NAME) == frozenset({KEY_A})

    @pytest.mark.parametrize(
        "malformed_row",
        [
            pytest.param("not-an-object", id="not-an-object"),
            pytest.param({**row(KEY_B), "routing_key": None}, id="null-routing-key"),
            pytest.param(
                {k: v for k, v in row(KEY_B).items() if k != "routing_key"},
                id="no-routing-key",
            ),
        ],
    )
    async def test_skips_a_malformed_row(self, session, malformed_row):
        session(ok([row(KEY_A), malformed_row]))

        assert await read_queue_binding_keys(QUEUE_NAME) == frozenset({KEY_A})

    async def test_warns_once_about_bindings_that_carry_arguments(
        self, session, caplog
    ):
        session(
            ok(
                [
                    row(KEY_A),
                    row(KEY_B, arguments={"x-match": "all"}),
                    row("another.key", arguments={"x-match": "any"}),
                ]
            )
        )

        await read_queue_binding_keys(QUEUE_NAME)

        warnings = [
            record
            for record in caplog.records
            if record.name == management_api.logger.name
            and record.levelno == logging.WARNING
        ]
        assert [record.getMessage() for record in warnings] == [
            f"Queue {QUEUE_NAME} has 2 binding(s) from the events exchange that "
            "carry arguments. The service never creates such a binding, and "
            "UpdateDurableQueue leaves them in place."
        ]

    async def test_does_not_warn_without_argument_bindings(self, session, caplog):
        session(ok([row(KEY_A)]))

        await read_queue_binding_keys(QUEUE_NAME)

        assert [r for r in caplog.records if r.name == management_api.logger.name] == []

    async def test_a_body_that_is_not_json_is_a_read_error(self, session):
        session(answer(200, b"<html>proxy login</html>"))

        with pytest.raises(ManagementApiReadError, match="not JSON"):
            await read_queue_binding_keys(QUEUE_NAME)

    async def test_a_body_that_is_not_a_list_is_a_read_error(self, session):
        session(answer(200, b'{"error": "unexpected"}'))

        with pytest.raises(ManagementApiReadError, match="not a JSON array"):
            await read_queue_binding_keys(QUEUE_NAME)

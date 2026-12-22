# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for how the binding reader in ``app.lib.rabbitmq.management_api``
retries: its read budget, the faults it retries and the statuses it does not,
which read errors are transient, and what a transient read error and the retry
warning say.

The read tests replace the HTTP session with ``FakeSession``, a hand-written
stand-in for the one ``aiohttp.ClientSession.get`` call the reader makes: it
records each request and answers from a script of outcomes, one per attempt.
The settings the reader reads (management URL and credential, AMQP URI) are
patched on the live settings object by the package's autouse
``management_settings`` fixture. The pause between attempts is patched on
the retrying decorator itself, by the package's autouse ``retry_pause``
fixture, so a retry test records the pause instead of sleeping it.
"""

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
import pytest_asyncio
import yaml
from notification_common.http_client.http_client import http_client

from app.lib.rabbitmq import management_api
from app.lib.rabbitmq.management_api import (
    ManagementApiReadError,
    read_queue_binding_keys,
)
from tests.fixtures.exception_text import record_text
from tests.app.lib.rabbitmq.management_api.fakes import (
    DEAD_LETTER_QUEUE,
    HANG,
    HANG_ON_READ,
    KEY_A,
    MANAGEMENT_PASSWORD,
    NOT_RETRIED_STATUSES,
    QUEUE_NAME,
    RETRIED_FAULTS,
    answer,
    ok,
    row,
)

CHART_VALUES = (
    Path(__file__).resolve().parents[5]
    / "helm"
    / "event-consumer-service"
    / "values.yaml"
)


# The retry tests shrink the per-attempt timeout to 0.05 s, so a whole read
# takes well under this. It bounds the test itself: a read the reader's own
# timeout failed to cover would otherwise hang the suite instead of failing.
TEST_HANG_GUARD_S = 2.0


def _chart_proxy_response_timeout_s() -> float:
    """The chart's ``httpProxy.timeoutPolicy.response``, in seconds."""
    values = yaml.safe_load(CHART_VALUES.read_text())
    response = values["httpProxy"]["timeoutPolicy"]["response"]
    assert response.endswith("s"), f"unexpected duration {response!r}"
    return float(response.removesuffix("s"))


class TestReadBudget:
    """
    The whole read -- every attempt and every pause -- fits inside the response
    timeout the chart's proxy gives a unary call, so the service answers the
    client before the proxy gives up on it.
    """

    def test_the_worst_case_read_fits_inside_the_proxys_response_timeout(self):
        worst_case = (
            management_api._MAX_ATTEMPTS * management_api._ATTEMPT_TIMEOUT_S
            + (management_api._MAX_ATTEMPTS - 1) * management_api._RETRY_BACKOFF_S
        )

        assert worst_case < _chart_proxy_response_timeout_s()

    def test_the_proxys_response_timeout_is_ten_seconds(self):
        # Pins the input to the test above, so a change to the chart value is
        # a deliberate edit here too.
        assert _chart_proxy_response_timeout_s() == 10.0


@pytest.mark.asyncio
class TestRetries:
    """A transient fault is retried once; the read gives up after two attempts."""

    @pytest.fixture(autouse=True)
    def short_attempt_timeout(self, mocker):
        # So the timeout case ends in milliseconds rather than 3 s per attempt.
        mocker.patch.object(management_api, "_ATTEMPT_TIMEOUT_S", 0.05)

    @staticmethod
    async def _read():
        """Read the bindings, failing the test rather than hanging it."""
        async with asyncio.timeout(TEST_HANG_GUARD_S):
            return await read_queue_binding_keys(QUEUE_NAME)

    @pytest.mark.parametrize("fault", RETRIED_FAULTS)
    async def test_a_fault_followed_by_an_answer_returns_the_answer(
        self, session, fault
    ):
        session(fault, ok([row(KEY_A)]))

        assert await self._read() == frozenset({KEY_A})

    @pytest.mark.parametrize("fault", RETRIED_FAULTS)
    async def test_a_repeated_fault_is_a_read_error(self, session, fault):
        session(fault, fault)

        with pytest.raises(ManagementApiReadError):
            await self._read()

    @pytest.mark.parametrize("fault", RETRIED_FAULTS)
    async def test_a_repeated_fault_stops_after_two_attempts(self, session, fault):
        fake = session(fault, fault, ok([]))

        with pytest.raises(ManagementApiReadError):
            await self._read()

        assert len(fake.requests) == 2

    async def test_pauses_half_a_second_between_attempts(self, session, retry_pause):
        session(answer(503), ok([]))

        await read_queue_binding_keys(QUEUE_NAME)

        retry_pause.assert_awaited_once_with(0.5)

    @pytest.mark.parametrize("hang", [HANG, HANG_ON_READ], ids=["connect", "body"])
    async def test_a_timeout_names_the_host_and_the_budget(self, session, hang):
        # The body case is the one that shows the per-attempt timeout covers
        # reading the answer, not only connecting.
        session(hang, hang)

        with pytest.raises(
            ManagementApiReadError,
            match="management API at broker.example.com did not answer within 0.05 s",
        ):
            await self._read()

    async def test_a_transport_error_is_named_by_its_class_only(
        self, session, management_settings, mocker
    ):
        # A transport error's own text can quote the URL it was given, and an
        # operator may have written credentials into it.
        leaky = aiohttp.ClientConnectionError(
            "cannot connect to http://user:url-s3cret@broker.example.com:15672"
        )
        session(leaky, leaky)

        with pytest.raises(ManagementApiReadError) as raised:
            await read_queue_binding_keys(QUEUE_NAME)

        assert str(raised.value) == (
            "the management API at broker.example.com could not be reached "
            "(ClientConnectionError)"
        )


@pytest.mark.asyncio
class TestNotRetriedStatuses:
    """
    401, 403 and 404 are answers about the credential or the vhost, which
    asking again cannot change: one attempt, one ERROR line with the likely
    cause.
    """

    @pytest.mark.parametrize("status", NOT_RETRIED_STATUSES)
    async def test_is_a_read_error_naming_the_status(self, session, status):
        session(answer(status), ok([]))

        with pytest.raises(ManagementApiReadError, match=f"HTTP {status}"):
            await read_queue_binding_keys(QUEUE_NAME)

    @pytest.mark.parametrize("status", NOT_RETRIED_STATUSES)
    async def test_makes_one_attempt(self, session, status):
        fake = session(answer(status), ok([]))

        with pytest.raises(ManagementApiReadError):
            await read_queue_binding_keys(QUEUE_NAME)

        assert len(fake.requests) == 1

    @pytest.mark.parametrize("status", NOT_RETRIED_STATUSES)
    async def test_logs_one_error(self, session, status, caplog):
        session(answer(status))

        with pytest.raises(ManagementApiReadError):
            await read_queue_binding_keys(QUEUE_NAME)

        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1

    @pytest.mark.parametrize(
        "status, cause",
        [
            pytest.param(
                401,
                "the username or password is wrong, the user has no `management` "
                "tag, or the user has no permission entry on the service's vhost",
                id="401",
            ),
            pytest.param(
                403,
                "the management API refused the credential access to the vhost's "
                "bindings",
                id="403",
            ),
            # Only the part that holds on every release: whether a missing
            # permission entry answers 404 depends on the RabbitMQ version.
            pytest.param(404, "the vhost does not exist", id="404"),
        ],
    )
    async def test_the_error_line_names_the_likely_cause(
        self, session, caplog, status, cause
    ):
        session(answer(status))

        with pytest.raises(ManagementApiReadError):
            await read_queue_binding_keys(QUEUE_NAME)

        (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert cause in error.getMessage()

    @pytest.mark.parametrize("status", NOT_RETRIED_STATUSES)
    async def test_the_error_line_names_the_queue_and_host(
        self, session, caplog, status
    ):
        session(answer(status))

        with pytest.raises(ManagementApiReadError):
            await read_queue_binding_keys(QUEUE_NAME)

        (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert error.getMessage().startswith(
            f"Could not read the bindings of queue {QUEUE_NAME} from the RabbitMQ "
            "management API at broker.example.com:"
        )

    @pytest.mark.parametrize("status", NOT_RETRIED_STATUSES)
    async def test_never_logs_the_password(self, session, caplog, status):
        session(answer(status))

        with pytest.raises(ManagementApiReadError):
            await read_queue_binding_keys(QUEUE_NAME)

        assert MANAGEMENT_PASSWORD not in caplog.text

    @pytest.mark.parametrize("status", NOT_RETRIED_STATUSES)
    async def test_never_puts_the_password_in_the_error(self, session, status):
        session(answer(status))

        with pytest.raises(ManagementApiReadError) as raised:
            await read_queue_binding_keys(QUEUE_NAME)

        assert MANAGEMENT_PASSWORD not in str(raised.value)

    @pytest.mark.parametrize("status", [400, 405])
    async def test_another_client_error_is_not_retried(self, session, status):
        fake = session(answer(status), ok([]))

        with pytest.raises(ManagementApiReadError, match=f"HTTP {status}"):
            await read_queue_binding_keys(QUEUE_NAME)

        assert len(fake.requests) == 1


@pytest.mark.asyncio
class TestReadErrorTransience:
    """
    ``transient`` tells the connect-time check whether asking again might
    succeed: True only for a fault that was retried and failed again.
    """

    @pytest.fixture(autouse=True)
    def short_attempt_timeout(self, mocker):
        mocker.patch.object(management_api, "_ATTEMPT_TIMEOUT_S", 0.05)

    @staticmethod
    async def _read_error() -> ManagementApiReadError:
        with pytest.raises(ManagementApiReadError) as raised:
            async with asyncio.timeout(TEST_HANG_GUARD_S):
                await read_queue_binding_keys(QUEUE_NAME)
        return raised.value

    @pytest.mark.parametrize("fault", RETRIED_FAULTS)
    async def test_a_repeated_retried_fault_is_transient(self, session, fault):
        session(fault, fault)

        assert (await self._read_error()).transient is True

    @pytest.mark.parametrize("status", [*NOT_RETRIED_STATUSES, 400, 405])
    async def test_a_status_that_is_not_retried_is_permanent(self, session, status):
        session(answer(status))

        assert (await self._read_error()).transient is False

    @pytest.mark.parametrize(
        "body",
        [b"<html>proxy login</html>", b'{"error": "unexpected"}'],
        ids=["not_json", "not_a_list"],
    )
    async def test_a_200_with_an_unusable_body_is_permanent(self, session, body):
        session(answer(200, body))

        assert (await self._read_error()).transient is False

    async def test_an_unparseable_amqp_uri_is_permanent(
        self, session, management_settings, mocker
    ):
        mocker.patch.object(
            management_settings, "rabbitmq_uri", "amqp://svc:amqp-s3cret@[broker"
        )
        session(ok([]))

        assert (await self._read_error()).transient is False

    async def test_the_shared_client_not_being_open_is_permanent(self, mocker):
        mocker.patch.object(http_client, "session", None)

        assert (await self._read_error()).transient is False


# A management URL with credentials written into it, and the two parts of its
# userinfo, which no error message or log line may carry.
USERINFO_MANAGEMENT_URL = (
    "http://sentinel-user:sentinel-secret@broker.example.com:15672"
)
USERINFO_PARTS = ("sentinel-user", "sentinel-secret")

# A response body, as an upstream proxy's error page might be, which no error
# message or log line may carry either.
SENTINEL_BODY = "sentinel-response-body <html>a proxy's error page</html>"

# Each fault that raises ``_TransientReadError``, built fresh per attempt, with
# the message its raise site composes. The two exceptions carry both sentinels
# in their own text, as a transport error quoting its URL would; the two
# statuses carry the body sentinel as their answer.
TRANSIENT_FAULTS = [
    pytest.param(
        SimpleNamespace(
            make=lambda: TimeoutError(f"{USERINFO_MANAGEMENT_URL} {SENTINEL_BODY}"),
            message="the management API at broker.example.com did not answer "
            "within 3 s",
        ),
        id="timeout",
    ),
    pytest.param(
        SimpleNamespace(
            make=lambda: aiohttp.ClientConnectionError(
                f"cannot connect to {USERINFO_MANAGEMENT_URL}: {SENTINEL_BODY}"
            ),
            message="the management API at broker.example.com could not be "
            "reached (ClientConnectionError)",
        ),
        id="transport",
    ),
    pytest.param(
        SimpleNamespace(
            make=lambda: answer(429, SENTINEL_BODY.encode()),
            message="the management API answered HTTP 429",
        ),
        id="429",
    ),
    pytest.param(
        SimpleNamespace(
            make=lambda: answer(503, SENTINEL_BODY.encode()),
            message="the management API answered HTTP 503",
        ),
        id="503",
    ),
]


@pytest.fixture
def userinfo_management_url(management_settings, mocker):
    """The management URL, with credentials written into it."""
    mocker.patch.object(
        management_settings, "rabbitmq_management_url", USERINFO_MANAGEMENT_URL
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("userinfo_management_url")
@pytest.mark.parametrize("fault", TRANSIENT_FAULTS)
@pytest.mark.parametrize("reader", ["bindings", "queue"])
class TestTransientReadErrorText:
    """
    Every ``_TransientReadError`` message, from each of its raise sites, is
    composed from fixed text plus the management API's host name, a status
    code, the attempt timeout, or the transport exception's class name: never
    a response body, nor the userinfo of a management URL an operator wrote
    credentials into. The timeout and
    transport sites are in ``_fetch``, which both readers share; the status
    site is in each reader (``_get_bindings`` and ``read_queue``).
    """

    @pytest_asyncio.fixture
    async def transient_error(self, reader, fault, session, dedicated_session):
        """The error the read raises when every attempt meets the fault."""
        if reader == "bindings":
            session(fault.make(), fault.make())
            read = read_queue_binding_keys(QUEUE_NAME)
        else:
            dedicated_session(fault.make())
            read = management_api.read_queue(DEAD_LETTER_QUEUE)

        with pytest.raises(ManagementApiReadError) as raised:
            await read
        return raised.value

    async def test_is_the_sites_transient_error(self, transient_error, fault):
        assert (type(transient_error), str(transient_error)) == (
            management_api._TransientReadError,
            fault.message,
        )

    async def test_holds_no_response_body(self, transient_error):
        assert SENTINEL_BODY not in str(transient_error)

    async def test_holds_no_url_userinfo(self, transient_error):
        assert [p for p in USERINFO_PARTS if p in str(transient_error)] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("userinfo_management_url")
@pytest.mark.parametrize("fault", TRANSIENT_FAULTS)
class TestRetryWarning:
    """
    The WARNING the bindings read's retry writes before its pause (tenacity's
    ``before_sleep_log``) quotes the ``_TransientReadError`` message and
    carries no ``exc_info``, so the transport exception chained beneath it,
    whose text can quote the management URL, is never printed.
    """

    @pytest_asyncio.fixture
    async def retry_warnings(self, fault, session, caplog):
        """The module's WARNING records when a fault is followed by an answer."""
        session(fault.make(), ok([]))

        await read_queue_binding_keys(QUEUE_NAME)

        return [
            r
            for r in caplog.records
            if r.name == management_api.logger.name and r.levelno == logging.WARNING
        ]

    async def test_one_warning_quotes_the_transient_error(self, retry_warnings, fault):
        assert [fault.message in r.getMessage() for r in retry_warnings] == [True]

    async def test_the_warning_carries_no_exc_info(self, retry_warnings):
        (warning,) = retry_warnings

        assert not warning.exc_info

    async def test_the_warning_holds_no_response_body(self, retry_warnings):
        (warning,) = retry_warnings

        assert SENTINEL_BODY not in record_text(warning)

    async def test_the_warning_holds_no_url_userinfo(self, retry_warnings):
        (warning,) = retry_warnings

        assert [p for p in USERINFO_PARTS if p in record_text(warning)] == []

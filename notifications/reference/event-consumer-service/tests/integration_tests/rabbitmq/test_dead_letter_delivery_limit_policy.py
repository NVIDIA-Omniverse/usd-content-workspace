# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REAL-broker tests for the dead-letter-queue policy (issue b.csc).

The dead-letter queue is a quorum queue declared with no ``x-delivery-limit``
and no dead-letter exchange of its own. On RabbitMQ 4.x such a queue gets a
default delivery limit of 20, and a dead letter whose returns go over it is
deleted without notice. Every way a browse session hands a dead letter back
is a return. The chart's hook therefore applies a second policy, the
dead-letter-queue policy, whose ``delivery-limit`` is high enough that returns
never delete a dead letter. This module checks that chain on a live broker:

- **The policy keeps a returned dead letter.** The policy is applied through
  the real ``public_scripts.apply_queue_policy`` module, with the delivery
  limit the chart ships, to a uuid-named quorum queue declared with the
  dead-letter queue's own arguments. One message is returned more than 20
  times by closing the channel that holds it, and it is still there. A
  channel close is the return every RabbitMQ 4.x version counts toward the
  limit (from 4.3 an explicit requeue no longer counts), so the test means
  the same thing on every broker it runs against.
- **The control.** The same sequence on the same kind of queue with no
  policy deletes the message on its 21st return. This is what shows the
  first arm can tell the difference, and on each CI broker it is the broker
  evidence for that line (the measurement behind this issue was taken on
  4.0.5).
- **The retrofit.** Applying the policy to a queue that already holds a
  message with returns on it lifts the limit for that message too, which is
  why the limit is carried by a policy rather than by a queue argument: an
  upgrade has to reach the dead-letter queue that already exists.
- **The read-only credential sees the policy.** A browse session warns when
  the dead-letter queue has no delivery limit of its own. It reads the
  queue's ``effective_policy_definition`` with the service's read-only
  management credential -- a user tagged ``management`` whose three
  permission patterns are empty -- so that field has to reach such a user,
  or the check would warn on a deployment that is fine.
- **The hook reports a competing policy.** Another regular policy that also
  matches the dead-letter queue is logged at WARNING when the hook runs, read
  from the policies the real management API lists.

Isolation
---------
Nothing here touches ``events.dlq`` or any ``event-queue:`` queue. Every queue,
policy and user this module creates is named with a uuid and with the
package's shared test-owned prefix (``owned_names``), and is deleted in
teardown. The prefix is what lets another module's before-and-after policy
snapshot, which runs at the same time under xdist, leave these policies out
rather than fail on them. What keeps each policy off every other queue is its
pattern, anchored to a uuid name:

- the dead-letter-queue policy and the competing policy a test puts beside it
  are both anchored to the rig's own uuid-named queue;
- the event-queue policy, which applying the dead-letter-queue policy through
  the real module also applies, is anchored to its own uuid name, which no
  queue has, so it matches nothing.

The dead-letter-queue policy carries a priority above any deployed policy
(``POLICY_PRIORITY``), so that a deployed pattern that happened to cover the
rig's queue could not leave a test measuring someone else's policy. The
event-queue policy sits at priority 0. The competing policy is put at
whatever priority its test needs, which can be above the dead-letter-queue
policy's. For those two, the uuid anchor, not the priority, is what keeps
them harmless.

Requirements
------------
A live broker with the management plugin. CI's ``integration:`` job runs the
``rabbitmq:<version>-management`` image with ``OMNI_EVENTS_REQUIRE_LIVE_BROKER``
set, and there an unreachable management API fails the module; elsewhere it
skips. The credential-creating arm also needs a credential that may create a
user, and skips when the configured one cannot.
"""

import asyncio
import json
import logging
import urllib.parse
import uuid
from pathlib import Path
from types import SimpleNamespace

import aio_pika
import aiohttp
import pytest
import pytest_asyncio
import yaml
from pydantic import SecretStr

from app.config import settings
from app.lib.rabbitmq import dead_letter_limit_check, management_api
from app.lib.rabbitmq.event_consumer_connector import EventConsumerConnector
from app.lib.rabbitmq.management_api import ManagementApiReadError
from public_scripts import apply_queue_policy
from public_scripts.apply_queue_policy import parse_amqp_uri
from tests.integration_tests.rabbitmq.conftest import _live_broker_required
from tests.integration_tests.rabbitmq.owned_names import OWNED_NAME_PREFIX, owned_name

CHART_VALUES = (
    Path(__file__).resolve().parents[3]
    / "helm"
    / "event-consumer-service"
    / "values.yaml"
)

# RabbitMQ 4.x's delivery limit for a quorum queue that sets none of its own.
DEFAULT_DELIVERY_LIMIT = 20

# The returns each arm makes. The control arm makes exactly enough for the
# broker to delete the message: one past the default limit. The policy arms
# make a few more than that, so a message they keep has outlived the default
# by a clear margin.
RETURNS_THAT_DELETE = DEFAULT_DELIVERY_LIMIT + 1
RETURNS_THAT_A_POLICY_SURVIVES = DEFAULT_DELIVERY_LIMIT + 5

# The returns the retrofit arm makes before the policy exists, and after.
# Together they go past the default; the first batch alone does not.
RETURNS_BEFORE_THE_RETROFIT = 15
RETURNS_AFTER_THE_RETROFIT = 10

# Above any deployed policy, for the reason
# test_consumer_timeout_policy.POLICY_PRIORITY gives: only one regular policy
# applies to a queue, and a pattern overlap must resolve in this module's
# favour rather than leave it measuring someone else's policy.
POLICY_PRIORITY = "100"

# How long to wait for a returned message to be deliverable again. A return
# takes milliseconds; the bound only keeps a message that never comes back
# from hanging the test. For the control arm it is also how long "deleted" is
# waited for, so it is generous.
REDELIVERY_TIMEOUT_S = 15.0
REDELIVERY_POLL_S = 0.05

# Per management call made by this module's own checks.
MANAGEMENT_TIMEOUT_S = 10.0

# Attempts per management call, and the pause between them. Under xdist the
# management API is shared by every worker's live tests, and one call has been
# seen to take longer than MANAGEMENT_TIMEOUT_S; a retry keeps that from
# failing a test for a reason unrelated to the code under test, as
# test_consumer_timeout_policy's retry budget does. Every call this module
# makes is idempotent (GET, PUT of a whole object, DELETE), so a retry after a
# timed-out attempt that did land is harmless.
MANAGEMENT_ATTEMPTS = 3
MANAGEMENT_RETRY_DELAY_S = 1.0

# What a management call retries on: the API could not be reached, or did not
# answer in time. A module-level tuple so the `except` stays a name, not an
# inline `except (A, B):` that Black 25 strips parens from on py3.14 (b.8qg).
_MANAGEMENT_FAULTS = (aiohttp.ClientError, TimeoutError)

# How long to wait for the management API to show a queue's effective
# policy. It is served from the stats collector, which lags the broker by
# seconds; test_consumer_timeout_policy measured about 5.
EFFECTIVE_POLICY_TIMEOUT_S = 60.0
EFFECTIVE_POLICY_POLL_S = 1.0

PROBE_BODY = b'{"event_type": "dead-letter-probe", "message": {"test": "m"}}'


def _chart_dead_letter_delivery_limit() -> int:
    """The delivery limit the chart's dead-letter-queue policy ships."""
    values = yaml.safe_load(CHART_VALUES.read_text())
    return values["policyHook"]["deadLetterPolicy"]["definition"]["deliveryLimit"]


def _management_base() -> tuple[str, str, str]:
    """The management API's base URL, username and password, from settings."""
    live = settings.settings
    return (
        live.rabbitmq_management_url.rstrip("/"),
        live.rabbitmq_management_username,
        live.rabbitmq_management_password.get_secret_value(),
    )


def _authorization(username: str, password: str) -> str:
    return aiohttp.encode_basic_auth(username, password)


def _vhost() -> str:
    return parse_amqp_uri(settings.settings.rabbitmq_uri)[1]


def _vhost_segment() -> str:
    return urllib.parse.quote(_vhost(), safe="")


async def _management(
    session, method, path, body=None, auth=None, attempts=MANAGEMENT_ATTEMPTS
) -> tuple[int, object]:
    """
    One management API call, with the configured credential by default.

    A call that cannot reach the API, or that times out, is tried again, up
    to ``attempts`` times; the last failure is raised. Any answer, whatever
    its status, is returned at once.

    :param auth: An ``Authorization`` header value to use instead.
    :param attempts: How many times to try; 1 for a single attempt.
    """
    base_url, username, password = _management_base()
    for attempt in range(1, attempts + 1):
        try:
            async with asyncio.timeout(MANAGEMENT_TIMEOUT_S):
                async with session.request(
                    method,
                    f"{base_url}{path}",
                    data=None if body is None else json.dumps(body),
                    headers={
                        "content-type": "application/json",
                        "Authorization": auth or _authorization(username, password),
                    },
                ) as response:
                    raw = await response.read()
                    return response.status, (json.loads(raw) if raw else None)
        except _MANAGEMENT_FAULTS:
            if attempt == attempts:
                raise
            await asyncio.sleep(MANAGEMENT_RETRY_DELAY_S)


async def _require_management_api(session) -> None:
    """
    Fail (CI) or skip (dev box) unless the management API answers.

    A single attempt: this asks whether the API is there at all, and a retry
    would only make every test pay the wait when it is not.
    """
    base_url, _username, _password = _management_base()
    try:
        status, _body = await _management(session, "GET", "/api/overview", attempts=1)
    except _MANAGEMENT_FAULTS as exc:
        problem = f"RabbitMQ management API unreachable at {base_url!r} ({exc!r})"
    else:
        if status == 200:
            return
        problem = f"RabbitMQ management API at {base_url!r} answered HTTP {status}"

    if _live_broker_required():
        pytest.fail(
            f"{problem}; a live broker with the management plugin is required "
            "here, because the dead-letter-queue policy is applied through it"
        )
    pytest.skip(
        f"{problem}. A broker policy has no AMQP equivalent, so this module "
        "cannot run without the management API. Enable the management plugin, "
        "or point OMNI_EVENTS_RABBITMQ_MANAGEMENT_URL at a broker that has it."
    )


async def _get_one(connection, queue_name):
    """
    Take the queue's one message on a fresh channel, unacked, and return it
    with that channel, or ``(None, None)`` if none arrives in time.

    A message the broker is still returning from a closed channel is not
    deliverable yet, so the read is retried until it arrives or
    ``REDELIVERY_TIMEOUT_S`` passes.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + REDELIVERY_TIMEOUT_S
    channel = await connection.channel()
    queue = await channel.get_queue(queue_name, ensure=False)
    while True:
        message = await queue.get(no_ack=False, fail=False)
        if message is not None:
            return message, channel
        if loop.time() >= deadline:
            await channel.close()
            return None, None
        await asyncio.sleep(REDELIVERY_POLL_S)


async def _return_by_channel_close(connection, queue_name, times) -> int:
    """
    Take the message and close its channel without settling it, ``times``
    times over. Each close returns the message to the queue.

    :return: How many times the message was delivered: ``times`` when every
        take found it, fewer when the broker deleted it on the way.
    """
    for delivered in range(times):
        message, channel = await _get_one(connection, queue_name)
        if message is None:
            return delivered
        await channel.close()
    return times


async def _publish_probe(connection, queue_name) -> None:
    channel = await connection.channel(publisher_confirms=True)
    try:
        await channel.default_exchange.publish(
            aio_pika.Message(
                body=PROBE_BODY, delivery_mode=aio_pika.DeliveryMode.PERSISTENT
            ),
            routing_key=queue_name,
        )
    finally:
        await channel.close()


async def _still_there(connection, queue_name) -> bool:
    """Whether the probe can still be taken from the queue."""
    message, channel = await _get_one(connection, queue_name)
    if message is None:
        return False
    await channel.close()
    return True


class _Rig(SimpleNamespace):
    """One uuid-named dead-letter-queue stand-in and the policies aimed at it."""


@pytest_asyncio.fixture
async def rig(live_broker_connection, monkeypatch):
    """
    A uuid-named quorum queue declared with the dead-letter queue's own
    arguments, and ``apply_dead_letter_policy()``, which applies the chart's
    dead-letter-queue policy to it through the real apply module. Teardown
    deletes the queue and both policies the module applied.
    """
    session = aiohttp.ClientSession()
    # Taken now, for the teardown: a test may point the settings at another
    # credential, and its patch can still be in force when this tears down.
    admin_auth = _authorization(*_management_base()[1:])
    vhost_segment = _vhost_segment()
    suffix = uuid.uuid4()
    # One suffix for the rig's queue and its policies, so a leftover can be
    # traced to its run; the shared prefix marks every one as test-owned.
    queue_name = f"{OWNED_NAME_PREFIX}dead-letter-queue-{suffix}"
    dead_letter_policy = f"{OWNED_NAME_PREFIX}dead-letter-policy-{suffix}"
    event_queue_policy = f"{OWNED_NAME_PREFIX}event-queue-policy-{suffix}"
    # A policy a test puts on the broker to compete with the chart's
    # dead-letter-queue policy; deleted with the others.
    competing_policy = f"{OWNED_NAME_PREFIX}competing-policy-{suffix}"
    connection = live_broker_connection
    declare_channel = None
    try:
        await _require_management_api(session)

        base_url, username, password = _management_base()
        for name, value in {
            "QUEUE_POLICY_MANAGEMENT_URL": base_url,
            "QUEUE_POLICY_MANAGEMENT_USERNAME": username,
            "QUEUE_POLICY_MANAGEMENT_PASSWORD": password,
            "OMNI_EVENTS_RABBITMQ_URI": settings.settings.rabbitmq_uri,
            "QUEUE_POLICY_VHOST": _vhost(),
            "QUEUE_POLICY_APPLY_TO": "quorum_queues",
            # The event-queue policy the module always applies. Its pattern
            # matches no queue, so it bounds nothing.
            "QUEUE_POLICY_NAME": event_queue_policy,
            "QUEUE_POLICY_PATTERN": f"^{event_queue_policy}$",
            "QUEUE_POLICY_PRIORITY": "0",
            "QUEUE_POLICY_DELIVERY_LIMIT": "10",
            "QUEUE_POLICY_MESSAGE_TTL_MS": "86400000",
            "QUEUE_POLICY_MAX_LENGTH": "100000",
            "QUEUE_POLICY_OVERFLOW": "drop-head",
            # The dead-letter-queue policy, aimed at this rig's queue only.
            "QUEUE_POLICY_DLQ_NAME": dead_letter_policy,
            "QUEUE_POLICY_DLQ_PATTERN": f"^{queue_name}$",
            "QUEUE_POLICY_DLQ_PRIORITY": POLICY_PRIORITY,
            "QUEUE_POLICY_DLQ_DELIVERY_LIMIT": str(_chart_dead_letter_delivery_limit()),
        }.items():
            monkeypatch.setenv(name, value)
        for name in (
            "QUEUE_POLICY_EXPIRES_MS",
            "QUEUE_POLICY_CONSUMER_TIMEOUT_MS",
            "QUEUE_POLICY_DLQ_MESSAGE_TTL_MS",
            "QUEUE_POLICY_DLQ_MAX_LENGTH",
        ):
            monkeypatch.delenv(name, raising=False)

        async def _declare():
            nonlocal declare_channel
            declare_channel = await connection.channel()
            await declare_channel.declare_queue(
                queue_name,
                durable=True,
                arguments=EventConsumerConnector._dead_letter_queue_arguments(),
            )

        async def _apply_dead_letter_policy():
            # The module is synchronous (urllib3); run it off the loop.
            await asyncio.to_thread(apply_queue_policy.apply_policy)

        async def _put_competing_policy(priority, definition):
            """A regular policy of the test's own that also matches only
            this rig's queue."""
            status, body = await _management(
                session,
                "PUT",
                f"/api/policies/{vhost_segment}/"
                f"{urllib.parse.quote(competing_policy, safe='')}",
                {
                    "pattern": f"^{queue_name}$",
                    "apply-to": "quorum_queues",
                    "priority": priority,
                    "definition": definition,
                },
                auth=admin_auth,
            )
            assert status in (201, 204), f"PUT competing policy: {status} {body!r}"

        yield _Rig(
            session=session,
            connection=connection,
            queue_name=queue_name,
            dead_letter_policy=dead_letter_policy,
            declare=_declare,
            apply_dead_letter_policy=_apply_dead_letter_policy,
            competing_policy=competing_policy,
            put_competing_policy=_put_competing_policy,
        )
    finally:
        cleanup_channel = None
        try:
            cleanup_channel = await connection.channel()
            await cleanup_channel.queue_delete(queue_name)
        except Exception:  # noqa: BLE001 - cleanup is best-effort
            logging.getLogger(__name__).debug(
                "Could not delete queue %r", queue_name, exc_info=True
            )
        for channel in (cleanup_channel, declare_channel):
            if channel is not None:
                try:
                    await channel.close()
                except Exception:  # noqa: BLE001 - cleanup is best-effort
                    pass
        # A policy left behind would keep matching on a shared broker, so a
        # failed delete is reported rather than swallowed. 404: never applied.
        left_behind = []
        for policy in (dead_letter_policy, event_queue_policy, competing_policy):
            try:
                status, _body = await _management(
                    session,
                    "DELETE",
                    f"/api/policies/{vhost_segment}/"
                    f"{urllib.parse.quote(policy, safe='')}",
                    auth=admin_auth,
                )
            except _MANAGEMENT_FAULTS as exc:
                left_behind.append(f"{policy} ({exc!r})")
            else:
                if status not in (204, 404):
                    left_behind.append(f"{policy} (HTTP {status})")
        await session.close()
        assert not left_behind, f"could not delete test policies: {left_behind}"


@pytest.mark.asyncio
class TestWithoutTheDeadLetterPolicy:
    """
    The control: the dead-letter queue's arguments alone leave it on the
    default limit, and a channel-close return deletes the message on its 21st
    return.
    """

    async def test_the_message_survives_its_twentieth_return(self, rig):
        await rig.declare()
        await _publish_probe(rig.connection, rig.queue_name)

        await _return_by_channel_close(
            rig.connection, rig.queue_name, DEFAULT_DELIVERY_LIMIT
        )

        assert await _still_there(rig.connection, rig.queue_name) is True

    async def test_the_message_is_deleted_on_its_twenty_first_return(self, rig):
        await rig.declare()
        await _publish_probe(rig.connection, rig.queue_name)

        await _return_by_channel_close(
            rig.connection, rig.queue_name, RETURNS_THAT_DELETE
        )

        assert await _still_there(rig.connection, rig.queue_name) is False


@pytest.mark.asyncio
class TestWithTheDeadLetterPolicy:
    """The chart's dead-letter-queue policy, applied through the real module,
    keeps a message however often it is returned."""

    async def test_every_return_delivers_the_message_again(self, rig):
        await rig.apply_dead_letter_policy()
        await rig.declare()
        await _publish_probe(rig.connection, rig.queue_name)

        delivered = await _return_by_channel_close(
            rig.connection, rig.queue_name, RETURNS_THAT_A_POLICY_SURVIVES
        )

        assert delivered == RETURNS_THAT_A_POLICY_SURVIVES

    async def test_the_message_is_still_there_after_the_returns(self, rig):
        await rig.apply_dead_letter_policy()
        await rig.declare()
        await _publish_probe(rig.connection, rig.queue_name)

        await _return_by_channel_close(
            rig.connection, rig.queue_name, RETURNS_THAT_A_POLICY_SURVIVES
        )

        assert await _still_there(rig.connection, rig.queue_name) is True

    async def test_the_policy_retrofits_a_queue_holding_a_returned_message(self, rig):
        # The upgrade case: the dead-letter queue and its dead letters exist,
        # with returns already counted, before the hook applies the policy.
        await rig.declare()
        await _publish_probe(rig.connection, rig.queue_name)
        await _return_by_channel_close(
            rig.connection, rig.queue_name, RETURNS_BEFORE_THE_RETROFIT
        )

        await rig.apply_dead_letter_policy()
        await _return_by_channel_close(
            rig.connection, rig.queue_name, RETURNS_AFTER_THE_RETROFIT
        )

        assert await _still_there(rig.connection, rig.queue_name) is True


@pytest.mark.asyncio
class TestTheHookReportsACompetingPolicy:
    """
    Another regular policy that matches the dead-letter queue either loses to
    the chart's dead-letter-queue policy or displaces it, and the broker says
    nothing either way. The hook reads the vhost's policies anyway, so it
    reports such a policy at WARNING; here against the policies a real
    management API lists.
    """

    async def test_an_outranked_policy_is_reported_with_its_bounds(self, rig, caplog):
        await rig.put_competing_policy(0, {"max-length": 5})

        with caplog.at_level(logging.WARNING, logger="apply_queue_policy"):
            await rig.apply_dead_letter_policy()

        assert (
            f"Policy '{rig.competing_policy}' (priority 0)" in caplog.text
            and "max-length=5" in caplog.text
        )

    async def test_an_outranking_policy_without_a_limit_is_reported(self, rig, caplog):
        await rig.put_competing_policy(int(POLICY_PRIORITY) + 1, {"max-length": 5})

        with caplog.at_level(logging.WARNING, logger="apply_queue_policy"):
            await rig.apply_dead_letter_policy()

        assert "it sets no delivery-limit" in caplog.text


async def _poll_queue(queue_name, done) -> dict:
    """
    Read the queue through ``management_api.read_queue`` until ``done``
    accepts the answer, or ``EFFECTIVE_POLICY_TIMEOUT_S`` passes; return the
    last answer.

    Reads a transient failure (one another attempt might not repeat) as
    "nothing yet", so the polls below try again rather than fail on one slow
    answer from a management API every xdist worker shares. If the last read
    before the deadline failed that way, that failure is raised, so a broker
    that never answered is reported as such. Any other failure is raised.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + EFFECTIVE_POLICY_TIMEOUT_S
    while True:
        last_failure = None
        try:
            queue = await management_api.read_queue(queue_name)
        except ManagementApiReadError as exc:
            if not exc.transient:
                raise
            queue, last_failure = {}, exc
        if done(queue):
            return queue
        if loop.time() >= deadline:
            if last_failure is not None:
                raise last_failure
            return queue
        await asyncio.sleep(EFFECTIVE_POLICY_POLL_S)


async def _effective_policy_definition(queue_name):
    """The queue's answer once its ``effective_policy_definition`` sets
    ``delivery-limit``, or the last answer (see ``_poll_queue``)."""

    def _done(queue):
        definition = queue.get("effective_policy_definition")
        return isinstance(definition, dict) and "delivery-limit" in definition

    return await _poll_queue(queue_name, _done)


async def _queue_with_effective_policy_field(queue_name):
    """The queue's answer once it carries an ``effective_policy_definition``
    field at all, which the stats collector adds a few seconds after the
    queue is declared, or the last answer (see ``_poll_queue``)."""
    return await _poll_queue(
        queue_name, lambda queue: "effective_policy_definition" in queue
    )


# The check's DEBUG lines for "could not tell": the read failed, or the answer
# had no effective policy yet. On either, the check logs no WARNING whatever
# the policy, so an attempt that logged one says nothing about the policy.
_COULD_NOT_TELL = (
    "Could not read dead-letter queue",
    "has no effective policy in the management API's answer yet",
)

# How many times to run the check while it could not tell, and the pause
# between runs. Its read is a single attempt with a 3 s timeout, against a
# management API every xdist worker shares.
CHECK_ATTEMPTS = 3
CHECK_RETRY_DELAY_S = 1.0


async def _run_the_check(caplog) -> str:
    """
    Run ``warn_if_no_delivery_limit`` until an attempt could tell, at most
    ``CHECK_ATTEMPTS`` times, and return what the last attempt logged, DEBUG
    included. The caller asserts the attempt could tell before judging it.
    """
    logger_name = dead_letter_limit_check.logger.name
    with caplog.at_level(logging.DEBUG, logger=logger_name):
        for attempt in range(1, CHECK_ATTEMPTS + 1):
            caplog.clear()
            await dead_letter_limit_check.warn_if_no_delivery_limit()
            logged = caplog.text
            if attempt == CHECK_ATTEMPTS or not any(
                line in logged for line in _COULD_NOT_TELL
            ):
                return logged
            await asyncio.sleep(CHECK_RETRY_DELAY_S)


def _could_not_tell(logged: str) -> list[str]:
    return [line for line in _COULD_NOT_TELL if line in logged]


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
class TestTheReadOnlyCredentialSeesTheDeadLetterPolicy:
    """
    The browse session's delivery-limit check reads the dead-letter queue
    with the documented read-only credential: a user tagged ``management``
    with a permission entry on the vhost whose three patterns are empty. The
    check runs only while the RabbitMQ management API switch is on, which
    this class turns on.
    """

    @pytest_asyncio.fixture
    async def read_only_user(self, rig, mocker):
        name = owned_name("limit-reader")
        password = f"pw-{uuid.uuid4()}"
        user_path = f"/api/users/{urllib.parse.quote(name, safe='')}"
        # Kept for the teardown, which runs while the settings still name the
        # read-only user.
        admin_auth = _authorization(*_management_base()[1:])

        status, body = await _management(
            rig.session, "PUT", user_path, {"password": password, "tags": "management"}
        )
        if status in (401, 403):
            pytest.skip(
                "creating a management user needs an administrator credential; "
                f"the configured one answered HTTP {status}"
            )
        assert status in (201, 204), f"creating the user returned {status}: {body!r}"

        try:
            status, body = await _management(
                rig.session,
                "PUT",
                f"/api/permissions/{_vhost_segment()}/"
                f"{urllib.parse.quote(name, safe='')}",
                {"configure": "", "write": "", "read": ""},
            )
            assert status in (
                201,
                204,
            ), f"granting empty permissions returned {status}: {body!r}"

            live = settings.settings
            mocker.patch.object(live, "rabbitmq_management_username", name)
            mocker.patch.object(
                live, "rabbitmq_management_password", SecretStr(password)
            )
            mocker.patch.object(live, "dead_letter_queue_name", rig.queue_name)
            yield name
        finally:
            await management_api.close_session()
            # A user left behind keeps a login on a shared broker, so a failed
            # delete is reported rather than swallowed.
            status, body = await _management(
                rig.session, "DELETE", user_path, auth=admin_auth
            )
            assert status in (
                204,
                404,
            ), f"could not delete test user {name!r}: HTTP {status} {body!r}"

    async def test_the_effective_policy_carries_the_delivery_limit(
        self, rig, read_only_user
    ):
        await rig.apply_dead_letter_policy()
        await rig.declare()

        queue = await _effective_policy_definition(rig.queue_name)

        assert (
            queue.get("effective_policy_definition", {}).get("delivery-limit")
            == _chart_dead_letter_delivery_limit()
        )

    async def test_the_check_does_not_warn_once_the_policy_shows(
        self, rig, read_only_user, caplog
    ):
        await rig.apply_dead_letter_policy()
        await rig.declare()
        queue = await _effective_policy_definition(rig.queue_name)
        # The precondition, asserted so this test cannot pass on its own: if
        # the stats collector never showed the policy, the check would take
        # its "could not tell" branch and log no WARNING whatever the policy.
        assert "delivery-limit" in (
            queue.get("effective_policy_definition") or {}
        ), f"the policy never showed in the management API's answer: {queue!r}"

        logged = await _run_the_check(caplog)

        # Without this, a read that failed would pass the assertion below.
        assert _could_not_tell(logged) == [], logged
        assert "no delivery limit of its own" not in logged

    async def test_the_check_warns_for_a_queue_without_the_policy(
        self, rig, read_only_user, caplog
    ):
        # The control: the same read on a queue no policy covers warns, so the
        # silence above is the policy's doing.
        await rig.declare()
        queue = await _queue_with_effective_policy_field(rig.queue_name)
        # Without the field the check logs only DEBUG; say so plainly rather
        # than fail on a missing WARNING.
        assert (
            "effective_policy_definition" in queue
        ), f"the management API never reported the queue's policy: {queue!r}"

        logged = await _run_the_check(caplog)

        # A read that failed is reported as such, not as a missing WARNING.
        assert _could_not_tell(logged) == [], logged
        assert "no delivery limit of its own" in logged

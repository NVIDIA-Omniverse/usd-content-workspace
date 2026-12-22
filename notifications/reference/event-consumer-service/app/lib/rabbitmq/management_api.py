# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Read queue state through the RabbitMQ management HTTP API.

AMQP has no operation that lists a queue's bindings or shows the policy in
force on it, and the service stores no copy of either, so this module asks
the broker over its management API. Three callers read through it, and
only while the ``rabbitmq_management_enabled`` switch
(``OMNI_EVENTS_RABBITMQ_MANAGEMENT_ENABLED``, off by default) is on; each
checks the switch itself, and with it off none of them calls into this module,
so no session is opened:

- UpdateDurableQueue replaces a queue's filters, so it has to know which
  bindings the queue holds right now (:func:`read_queue_binding_keys`). The
  broker's own bindings are the only record that cannot drift from what is
  actually routing. With the switch off, the update instead trusts the
  client's ``current_filter_groups`` and does not read through this module.
- With permissions enabled, the connect-time check of a durable consume
  stream (``app.lib.rabbitmq.durable_denials.check_storage_grants``) reads
  the bindings when the consuming principal lacks a storage-event
  permission, to warn if the queue's filters select events that principal
  cannot receive. It runs in the background and changes nothing. A check
  that completes, or whose read fails in a way asking again cannot change
  (``transient`` is False), is not repeated for the same queue and principal
  on the pod for ten minutes; one that fails otherwise is retried by the next
  connect.
- When a dead-letter browse session opens, a background check
  (``app.lib.rabbitmq.dead_letter_limit_check``) reads the dead-letter
  queue's arguments and effective policy (:func:`read_queue`), to warn when
  the queue has no delivery limit of its own. It changes nothing either, and
  runs once per session.

**The connection pools.** UpdateDurableQueue reads through the service's
shared ``http_client`` session, as every other in-service HTTP call does. The
two background checks read through a session of this module's own
(:func:`get_session`, chosen by ``dedicated_pool=True``), whose connector
allows at most ``_MAX_CONNECTIONS`` connections. Each check first takes one
of as many slots (:func:`get_check_read_slots`), so a burst of checks -- a
reconnect wave of durable consumers that lack a storage permission, say --
waits for a slot, with no time limit, before any read starts, instead of
filling the shared pool. Warn-only background reads can therefore hold up
neither the authorization and token calls nor a user's UpdateDurableQueue.
The session and the slots are created lazily, inside the running event loop,
and :func:`close_session` closes the session when the service stops
(``app.main.run``).

**The credential.** The service reads the API with a credential of its own,
configured through ``OMNI_EVENTS_RABBITMQ_MANAGEMENT_URL``,
``OMNI_EVENTS_RABBITMQ_MANAGEMENT_USERNAME`` and
``OMNI_EVENTS_RABBITMQ_MANAGEMENT_PASSWORD``, which are required only while
the switch is on. The minimum privilege is a user
tagged ``management`` with a permission entry on the service's vhost whose
configure, write and read patterns are all empty::

    rabbitmqctl set_user_tags <user> management
    rabbitmqctl set_permissions -p <vhost> <user> '' '' ''

Without a management-family tag the API answers 401. Without the permission
entry on the vhost it also answers 401 ("User not authorised to access virtual
host") on most releases, including the 4.1 line; only recent 4.3 patches answer
404 instead. It is never the policy hook's ``policymaker`` credential, which is
used at deploy time only.

Any process that obtains the read-only management credential can list the
names of every queue, exchange and binding in the service's vhost -- including
durable queue ids and the reconnect tokens embedded in non-durable queue names
-- and can do nothing else on the broker, because every consume, publish,
declare, bind, unbind and delete it attempts is checked against its resource
permissions, which are empty. A reconnect token learned this way lets an
authenticated principal attach to that stream, subject to its own per-event
authorization, and it receives only the events that principal is allowed to see.
The credential grants no event data the pod's existing AMQP credential does not
already grant.

**The vhost** is the one in the service's AMQP URI, parsed by
``public_scripts.apply_queue_policy.parse_amqp_uri``, the single parse that
matches the AMQP client. There is no separate vhost setting, so the read
cannot be aimed at a vhost the service does not consume from.

**What is read.** Of the bindings, only those from the ``events`` exchange to
the queue whose arguments are empty. The service creates only argument-less
bindings, and they are what UpdateDurableQueue manages. A binding that
carries arguments was made by something else; it is left out of the result,
so it is never unbound, and it is reported in one WARNING. Of a queue's
description, :func:`read_queue` returns the whole JSON object and leaves the
caller to pick the fields it needs.

**Failure.** Every failure raises :class:`ManagementApiReadError` and nothing
else; its message names the cause and never carries the password or a URL
with credentials in it. For the bindings read, a dropped connection, a
timeout, a 429 or a 5xx is retried once. A 401, 403 or 404 is not retried,
because asking again with the same credential cannot change the answer, and
it is logged once at ERROR with the likely cause. The whole read, both
attempts and the pause between them, stays well under the 10 s unary
response timeout of the chart's proxy. :func:`read_queue` makes one attempt
and logs nothing; its caller logs a failure at DEBUG. A background check
waits for its slot before the read starts, so neither the time bound nor the
retry covers that wait: they cover only the exchange with the broker.
"""

import asyncio
import base64
import functools
import json
import logging
import ssl
import urllib.parse

import aiohttp
import certifi
from notification_common.http_client.http_client import http_client
from notification_common.rabbitmq.rabbitmq_connector import RabbitMQConnector
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_fixed,
)

from app.config import settings
from app.lib.queue_names import redact_queue_name
from public_scripts.apply_queue_policy import parse_amqp_uri

logger = logging.getLogger(__name__)

# The read budget. Two attempts of at most 3 s each, with 0.5 s between them,
# is 6.5 s in the worst case, inside the 10 s response timeout the chart's
# proxy applies (httpProxy.timeoutPolicy.response in values.yaml). A longer
# budget would have the proxy answer the client before the service did. The
# per-attempt bound covers connecting and reading together.
_MAX_ATTEMPTS = 2
_ATTEMPT_TIMEOUT_S = 3.0
_RETRY_BACKOFF_S = 0.5

# The most background checks (the durable connect-time check and the
# dead-letter browse session's check) reading from the management API at
# once, and the most connections their session holds open. Every read is one
# small GET to one host, so a handful serve even a reconnect wave of checks;
# further checks wait for a slot (get_check_read_slots) before their read starts. It
# is small on purpose: the management API is a shared broker component, and
# this pool exists so that warn-only background checks can never crowd out
# the authorization and token calls, or UpdateDurableQueue's reads, on the
# shared pool (see the module docstring). The slots and the connector limit
# are the same number, so a check holding a slot never waits for a connection.
_MAX_CONNECTIONS = 8

# The background checks' own session and read slots, each with the event
# loop it was created in. Created on first use, never at import, because a
# session and an asyncio semaphore are each bound to one event loop.
_session: aiohttp.ClientSession | None = None
_session_loop: asyncio.AbstractEventLoop | None = None
_check_read_slots: asyncio.Semaphore | None = None
_check_read_slots_loop: asyncio.AbstractEventLoop | None = None

# The statuses that are not retried, with the cause each one most likely has.
# A credential with no permission entry on the vhost gets 401 on most RabbitMQ
# releases (the 4.1 line included) and 404 only on recent 4.3 patches, so both
# causes name it.
_NOT_RETRIED_CAUSES = {
    401: (
        "the management API rejected the credential: the username or password "
        "is wrong, the user has no `management` tag, or the user has no "
        "permission entry on the service's vhost"
    ),
    403: "the management API refused the credential access to the vhost's bindings",
    404: (
        "the vhost does not exist (or, on newer RabbitMQ releases, the "
        "credential has no permission entry on it)"
    ),
}


class ManagementApiReadError(Exception):
    """
    A read from the management API failed: the queue's bindings, or its
    description, could not be read.

    The message names the cause in words safe to log. The service composes it
    from fixed text, a status code, the attempt timeout, an exception class
    name and the management API's host name, so it never holds the password,
    a URL with credentials in it, or a response body.

    ``transient`` says whether a later read might succeed where this one
    failed. It is False for a failure asking again cannot change -- a 401,
    403 or 404, another non-retried status, a body that is not a JSON array,
    or an AMQP URI the vhost cannot be parsed from -- and True for a dropped
    connection, a timeout, a 429 or a 5xx, which the bindings read retries
    once before raising. UpdateDurableQueue and the dead-letter browse
    session's check do not read it; the durable connect-time check uses it to
    decide whether the next connect should try again.
    """

    transient: bool = False


class _TransientReadError(ManagementApiReadError):
    """
    A failure that another attempt might not repeat; the only kind the
    bindings read retries.

    Its message never holds a response body or a URL's userinfo (the
    credentials an operator may write into the management URL), nor the text
    of the transport exception it is raised from, which can quote that URL.
    Every raise site composes it from fixed text, the host name
    (``_management_host``, which drops userinfo), a status code, the attempt
    timeout, or the transport exception's class name. This matters because
    the bindings read's retry WARNING (tenacity's ``before_sleep_log``) logs
    the message verbatim, without the shared safe-exception helpers. That
    WARNING logs no traceback, so the chained transport exception is never
    printed; passing ``exc_info`` to it would print that exception's text.
    """

    transient = True


@functools.cache
def _tls_context() -> ssl.SSLContext:
    """
    Verify the management API's certificate against certifi's CA bundle.

    The same verification the policy hook applies to the same API
    (``public_scripts.apply_queue_policy``). Built once: loading the bundle
    on every read would cost a file parse per update. aiohttp ignores it for
    an ``http://`` URL.
    """
    return ssl.create_default_context(cafile=certifi.where())


def get_session() -> aiohttp.ClientSession:
    """
    The background checks' own management API session, created on first
    use. UpdateDurableQueue never uses it.

    It is created inside the running event loop with a connector capped at
    ``_MAX_CONNECTIONS``, and reused while it stays open in that loop. A
    session that was closed, or that belongs to another event loop (a test's
    earlier loop, which may be closed by now), is replaced rather than reused;
    the old one is not touched, because a session can only be closed from its
    own loop.

    :raises RuntimeError: If no event loop is running.
    """
    global _session, _session_loop
    loop = asyncio.get_running_loop()
    if _session is None or _session.closed or _session_loop is not loop:
        connector = aiohttp.TCPConnector(limit=_MAX_CONNECTIONS)
        _session = aiohttp.ClientSession(connector=connector)
        _session_loop = loop
    return _session


def get_check_read_slots() -> asyncio.Semaphore:
    """
    The slots a background check takes before its read, created on
    first use in the running event loop.

    ``_MAX_CONNECTIONS`` of them, the same as the dedicated session's
    connection limit, so a check holding a slot always finds a free
    connection, and the read's per-attempt time bound covers only the broker
    exchange. Checks beyond that wait here with no time limit, and a check
    cancelled while waiting simply stops waiting. UpdateDurableQueue never
    takes a slot. Slots that belong to another event loop are replaced, for
    the reason ``get_session`` gives.

    :raises RuntimeError: If no event loop is running.
    """
    global _check_read_slots, _check_read_slots_loop
    loop = asyncio.get_running_loop()
    if _check_read_slots is None or _check_read_slots_loop is not loop:
        _check_read_slots = asyncio.Semaphore(_MAX_CONNECTIONS)
        _check_read_slots_loop = loop
    return _check_read_slots


async def close_session() -> None:
    """
    Close this module's session, if one is open, and drop the check read
    slots. Idempotent.

    Safe when no session was ever created. A session that belongs to another
    event loop is dropped rather than closed, for the reason ``get_session``
    gives. A later read creates a new session and new slots.
    """
    global _session, _session_loop, _check_read_slots, _check_read_slots_loop
    session, session_loop = _session, _session_loop
    _session = None
    _session_loop = None
    _check_read_slots = None
    _check_read_slots_loop = None
    if session is None or session.closed:
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        return
    if session_loop is running:
        await session.close()


def _authorization_header() -> str:
    """The HTTP Basic ``Authorization`` value for the configured credential."""
    username = settings.settings.rabbitmq_management_username
    password = settings.settings.rabbitmq_management_password.get_secret_value()
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return f"Basic {token}"


def _service_vhost() -> str:
    """
    The vhost the service consumes from, taken from its AMQP URI.

    :raises ManagementApiReadError: If the URI cannot be parsed. Neither the
        URI nor the parser's message is passed on: the URI carries the AMQP
        credential.
    """
    try:
        return parse_amqp_uri(settings.settings.rabbitmq_uri)[1]
    except ValueError:
        raise ManagementApiReadError(
            "the vhost could not be determined because the service's AMQP URI "
            "is not a valid URI"
        ) from None


def _bindings_url(vhost: str, queue_name: str) -> str:
    """
    The management API URL listing the bindings from the events exchange to
    the queue.

    Each path segment is percent-encoded with nothing left safe, so the
    default vhost ``/`` travels as ``%2F`` and a ``/`` inside a name cannot
    split a segment.
    """
    # Stripped as the startup check strips it, so a URL that check accepted
    # with surrounding whitespace is used as the check saw it.
    base = settings.settings.rabbitmq_management_url.strip().rstrip("/")
    segments = (vhost, RabbitMQConnector.EXCHANGE_NAME, queue_name)
    vhost_part, exchange_part, queue_part = (
        urllib.parse.quote(segment, safe="") for segment in segments
    )
    return f"{base}/api/bindings/{vhost_part}/e/{exchange_part}/q/{queue_part}"


def _management_host() -> str:
    """The management API's host name, for log lines; never its credentials."""
    try:
        host = urllib.parse.urlsplit(settings.settings.rabbitmq_management_url)
        return host.hostname or "<no host>"
    except ValueError:
        return "<unparseable URL>"


def _queue_url(vhost: str, queue_name: str) -> str:
    """
    The management API URL describing one queue, with each path segment
    percent-encoded as in :func:`_bindings_url`.
    """
    base = settings.settings.rabbitmq_management_url.strip().rstrip("/")
    vhost_part, queue_part = (
        urllib.parse.quote(segment, safe="") for segment in (vhost, queue_name)
    )
    return f"{base}/api/queues/{vhost_part}/{queue_part}"


async def _fetch(url: str, dedicated_pool: bool) -> tuple[int, bytes]:
    """
    One GET against the management API, returning the status and, for a 200,
    the body. Logs nothing.

    :param dedicated_pool: Read through this module's own session
        (:func:`get_session`) instead of the service's shared one.

    :raises _TransientReadError: On a transport failure or a timeout.
    :raises ManagementApiReadError: When the shared session is not open.
    """
    if dedicated_pool:
        session = get_session()
    else:
        session = http_client.session
        if session is None:
            raise ManagementApiReadError("the service's HTTP client is not open")

    headers = {"Authorization": _authorization_header()}
    try:
        async with asyncio.timeout(_ATTEMPT_TIMEOUT_S):
            async with session.get(url, headers=headers, ssl=_tls_context()) as rsp:
                status = rsp.status
                body = await rsp.read() if status == 200 else b""
    except TimeoutError as exc:
        raise _TransientReadError(
            f"the management API at {_management_host()} did not answer within "
            f"{_ATTEMPT_TIMEOUT_S:g} s"
        ) from exc
    except Exception as exc:
        # The class name only: a transport error's text can quote the URL it
        # was given, and an operator may have written credentials into it.
        raise _TransientReadError(
            f"the management API at {_management_host()} could not be reached "
            f"({type(exc).__name__})"
        ) from exc
    return status, body


def _decode_json(body: bytes) -> object:
    """
    Decode a 200 answer's body.

    :raises ManagementApiReadError: When the body is not JSON.
    """
    try:
        return json.loads(body)
    except ValueError:
        raise ManagementApiReadError(
            "the management API answered 200 with a body that is not JSON"
        ) from None


@retry(
    stop=stop_after_attempt(_MAX_ATTEMPTS),
    wait=wait_fixed(_RETRY_BACKOFF_S),
    retry=retry_if_exception_type(_TransientReadError),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
async def _get_bindings(
    url: str, queue_name: str, dedicated_pool: bool = False
) -> object:
    """
    One attempt at the bindings listing, returning the decoded JSON body.

    The status is classified outside the request (:func:`_fetch`), so only a
    failure to reach the API or to read its answer in time counts as
    transient there.

    :param dedicated_pool: Read through this module's own session
        (:func:`get_session`) instead of the service's shared one.

    :raises _TransientReadError: On a transport failure, a timeout, a 429 or a
        5xx.
    :raises ManagementApiReadError: On any other non-200 status, or a 200
        whose body is not JSON.
    """
    status, body = await _fetch(url, dedicated_pool)

    if status == 200:
        return _decode_json(body)

    if status in _NOT_RETRIED_CAUSES:
        cause = _NOT_RETRIED_CAUSES[status]
        logger.error(
            "Could not read the bindings of queue %s from the RabbitMQ "
            "management API at %s: HTTP %d, %s.",
            redact_queue_name(queue_name),
            _management_host(),
            status,
            cause,
        )
        raise ManagementApiReadError(f"HTTP {status}: {cause}")

    if status == 429 or status >= 500:
        raise _TransientReadError(f"the management API answered HTTP {status}")

    raise ManagementApiReadError(f"the management API answered HTTP {status}")


async def read_queue_binding_keys(
    queue_name: str, *, dedicated_pool: bool = False
) -> frozenset[str]:
    """
    Return the routing keys of the queue's argument-less ``events`` bindings.

    :param queue_name: The queue's broker name (``event-queue:<queue_id>``),
        not the client-facing id.
    :param dedicated_pool: Read through this module's own small connection
        pool rather than the service's shared HTTP session. Only the
        connect-time check passes True; UpdateDurableQueue leaves it False.
        See the module docstring.
    :return: The routing keys, de-duplicated. Empty when the queue has no
        such binding.

    :raises ManagementApiReadError: If the bindings could not be read; see
        the module docstring for which failures are retried.
    """
    url = _bindings_url(_service_vhost(), queue_name)
    rows = await _get_bindings(url, queue_name, dedicated_pool)
    if not isinstance(rows, list):
        raise ManagementApiReadError(
            "the management API's bindings listing is not a JSON array"
        )

    exchange = RabbitMQConnector.EXCHANGE_NAME
    keys: set[str] = set()
    with_arguments = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if (
            row.get("source") != exchange
            or row.get("destination") != queue_name
            or row.get("destination_type") != "queue"
        ):
            continue
        if row.get("arguments"):
            with_arguments += 1
            continue
        routing_key = row.get("routing_key")
        if isinstance(routing_key, str):
            keys.add(routing_key)

    if with_arguments:
        logger.warning(
            "Queue %s has %d binding(s) from the %s exchange that carry "
            "arguments. The service never creates such a binding, and "
            "UpdateDurableQueue leaves them in place.",
            redact_queue_name(queue_name),
            with_arguments,
            exchange,
        )

    return frozenset(keys)


async def read_queue(queue_name: str) -> dict:
    """
    Return the management API's description of one queue in the service's
    vhost (``GET /api/queues/{vhost}/{name}``), as a JSON object.

    Read through this module's own session (``dedicated_pool``), in a single
    attempt with no retry, and it logs nothing: its one caller, the
    dead-letter browse session's delivery-limit check
    (``app.lib.rabbitmq.dead_letter_limit_check``), is warn-only and treats
    every failure as "could not tell". The caller takes a slot from
    :func:`get_check_read_slots` first.

    :param queue_name: The queue's broker name.

    :raises ManagementApiReadError: On a transport failure, a timeout, any
        status but 200, or a body that is not a JSON object.
    """
    url = _queue_url(_service_vhost(), queue_name)
    status, body = await _fetch(url, dedicated_pool=True)
    if status == 429 or status >= 500:
        raise _TransientReadError(f"the management API answered HTTP {status}")
    if status != 200:
        raise ManagementApiReadError(f"the management API answered HTTP {status}")
    queue = _decode_json(body)
    if not isinstance(queue, dict):
        raise ManagementApiReadError(
            "the management API's queue description is not a JSON object"
        )
    return queue

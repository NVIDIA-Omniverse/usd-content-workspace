# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The fake broker and shared values for the queue policy applier's unit tests.

This package holds the unit tests for the queue policy applier (issues b.9dd
and b.csc). :mod:`public_scripts.apply_queue_policy` runs in the chart's
post-install/post-upgrade hook Job. It is entirely
env-driven and its only side effect is at most three calls to the RabbitMQ
management API -- one list GET, then a PUT for each policy that differs -- so
the whole module is exercised in this package with the environment set by
fixture and a hand-written fake standing in at the ``urllib3.PoolManager``
boundary. Every test therefore asserts what the module would put on the wire,
which is the actual contract.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

MANAGEMENT_URL = "https://broker.example.com:15672"
VHOST = "events"
POLICY_NAME = "event-queue-limits"
PATTERN = "^event-queue:"
USERNAME = "policy-admin"
PASSWORD = "s3cret-pw"

# The AMQP URI the service itself uses; its path segment IS the vhost, and with
# no `QUEUE_POLICY_VHOST` it is the vhost the policy targets.
SERVICE_USERINFO = "svc:pw@"
SERVICE_URI = f"amqps://{SERVICE_USERINFO}broker.example.com/{VHOST}"

POLICY_PATH = f"/api/policies/{VHOST}/{POLICY_NAME}"
POLICY_URL = f"{MANAGEMENT_URL}{POLICY_PATH}"

# The one read: every policy on the vhost, in a single list GET.
POLICIES_PATH = f"/api/policies/{VHOST}"
POLICIES_URL = f"{MANAGEMENT_URL}{POLICIES_PATH}"

DLQ_POLICY_NAME = "dead-letter-queue-limits"
DLQ_PATTERN = r"^events\.dlq$"
DLQ_DELIVERY_LIMIT = 1000000000
DLQ_POLICY_PATH = f"/api/policies/{VHOST}/{DLQ_POLICY_NAME}"

# The event-queue rows of the chart's stock render of the policyHook block. The
# dead-letter-queue rows are in `DEAD_LETTER_ENV` and are set only by the
# `dead_letter_env` fixture, so every test that does not ask for them runs the
# render with `policyHook.deadLetterPolicy.enabled: false`: the event-queue
# policy alone, as before the dead-letter-queue policy existed.
DEFAULT_ENV = {
    "QUEUE_POLICY_MANAGEMENT_URL": MANAGEMENT_URL,
    "QUEUE_POLICY_MANAGEMENT_USERNAME": USERNAME,
    "QUEUE_POLICY_MANAGEMENT_PASSWORD": PASSWORD,
    "QUEUE_POLICY_NAME": POLICY_NAME,
    "QUEUE_POLICY_PATTERN": PATTERN,
    "QUEUE_POLICY_PRIORITY": "0",
    "QUEUE_POLICY_APPLY_TO": "quorum_queues",
    "QUEUE_POLICY_DELIVERY_LIMIT": "10",
    "QUEUE_POLICY_MESSAGE_TTL_MS": "86400000",
    "QUEUE_POLICY_MAX_LENGTH": "100000",
    "QUEUE_POLICY_OVERFLOW": "drop-head",
    "QUEUE_POLICY_EXPIRES_MS": "86400000",
    "OMNI_EVENTS_RABBITMQ_URI": SERVICE_URI,
}

# Variables the chart's stock render does NOT emit, cleared so a shell that
# happens to export one cannot change what these tests are testing.
# `consumerTimeoutMs` defaults to null and `managementApi.vhost` to "", and the
# template omits each whole env row rather than rendering it blank, so their
# absence here IS the stock render. With no `QUEUE_POLICY_VHOST`, every test in
# this package runs the derived-vhost path: the vhost comes from `SERVICE_URI`.
OMITTED_ENV = (
    "QUEUE_POLICY_CONSUMER_TIMEOUT_MS",
    "QUEUE_POLICY_VHOST",
    "QUEUE_POLICY_DLQ_NAME",
    "QUEUE_POLICY_DLQ_PATTERN",
    "QUEUE_POLICY_DLQ_PRIORITY",
    "QUEUE_POLICY_DLQ_DELIVERY_LIMIT",
    "QUEUE_POLICY_DLQ_MESSAGE_TTL_MS",
    "QUEUE_POLICY_DLQ_MAX_LENGTH",
)

# The dead-letter-queue rows of the chart's stock render. The two optional
# bounds default to null, and the template omits their rows.
DEAD_LETTER_ENV = {
    "QUEUE_POLICY_DLQ_NAME": DLQ_POLICY_NAME,
    "QUEUE_POLICY_DLQ_PATTERN": DLQ_PATTERN,
    "QUEUE_POLICY_DLQ_PRIORITY": "1",
    "QUEUE_POLICY_DLQ_DELIVERY_LIMIT": str(DLQ_DELIVERY_LIMIT),
}

EXPECTED_DEFINITION = {
    "delivery-limit": 10,
    "message-ttl": 86400000,
    "max-length": 100000,
    "overflow": "drop-head",
    "expires": 86400000,
}

EXPECTED_POLICY = {
    "pattern": PATTERN,
    "apply-to": "quorum_queues",
    "priority": 0,
    "definition": EXPECTED_DEFINITION,
}

EXPECTED_DLQ_POLICY = {
    "pattern": DLQ_PATTERN,
    "apply-to": "quorum_queues",
    "priority": 1,
    "definition": {"delivery-limit": DLQ_DELIVERY_LIMIT},
}


@dataclass
class _Call:
    method: str
    url: str
    headers: dict = field(default_factory=dict)
    body: bytes | None = None
    timeout: object = None


class FakeResponse:
    """The two attributes the module reads off a urllib3 response."""

    def __init__(self, status: int, data: object = b""):
        self.status = status
        if isinstance(data, (bytes, str)):
            self.data = data if isinstance(data, bytes) else data.encode()
        else:
            self.data = json.dumps(data).encode()


class FakeBroker:
    """Stands in for ``urllib3.PoolManager`` at the management-API boundary.

    Each of ``get``/``put`` takes a single outcome (reused for every call) or a
    list consumed in order; an ``Exception`` outcome is raised instead of
    returned, which is how transport failures are simulated. By default the
    list GET answers 200 with an empty list -- a vhost holding none of these
    policies, the normal state on a first install -- and every PUT succeeds.
    """

    def __init__(self, *, get: object = None, put: object = None):
        self._outcomes = {
            "GET": _as_outcomes(get if get is not None else listed()),
            "PUT": _as_outcomes(put if put is not None else FakeResponse(204)),
        }
        self.calls: list[_Call] = []

    def request(self, method, url, headers=None, body=None, timeout=None):
        self.calls.append(_Call(method, url, dict(headers or {}), body, timeout))
        outcomes = self._outcomes[method]
        outcome = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    @property
    def methods(self) -> list[str]:
        return [call.method for call in self.calls]

    def call(self, method: str) -> _Call:
        matching = [call for call in self.calls if call.method == method]
        assert matching, f"no {method} was issued; calls were {self.methods}"
        return matching[0]

    def sent_policy(self) -> dict:
        return json.loads(self.call("PUT").body)

    def put_urls(self) -> list[str]:
        return [call.url for call in self.calls if call.method == "PUT"]

    def sent_policy_at(self, url: str) -> dict:
        matching = [c for c in self.calls if c.method == "PUT" and c.url == url]
        assert matching, f"no PUT to {url}; PUTs went to {self.put_urls()}"
        return json.loads(matching[0].body)


def _as_outcomes(outcome: object) -> list:
    return list(outcome) if isinstance(outcome, list) else [outcome]


def listed(*policies: object) -> FakeResponse:
    """The list GET's answer: these policies, as the management API lists them."""
    return FakeResponse(200, list(policies))


def broker_policy(**overrides) -> dict:
    """An existing-policy body as the management API returns it.

    The broker echoes back TOP-LEVEL fields that were never PUT (``vhost``,
    ``name``), and the comparison ignores those. Everything the chart owns --
    ``pattern``, ``apply-to``, ``priority``, and the whole ``definition``
    object -- is compared exactly.
    """
    body = {
        "vhost": VHOST,
        "name": POLICY_NAME,
        **json.loads(json.dumps(EXPECTED_POLICY)),
    }
    body.update(overrides)
    return body


def broker_dlq_policy(**overrides) -> dict:
    """The dead-letter-queue policy as the management API lists it."""
    body = {
        "vhost": VHOST,
        "name": DLQ_POLICY_NAME,
        **json.loads(json.dumps(EXPECTED_DLQ_POLICY)),
    }
    body.update(overrides)
    return body


def warning_messages(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "apply_queue_policy" and record.levelno == logging.WARNING
    ]

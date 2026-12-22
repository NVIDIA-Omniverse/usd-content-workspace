# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The applier end to end, against a live HTTP server on a real socket.

The claim pinned here:

- **The real transport.** Every other test in this package replaces
  ``pool.request``, so nothing in them would notice a URL assembled wrong at
  the urllib3 boundary, a credential that never became a header, or a body
  that never got encoded.
  ``TestAgainstALiveManagementApi`` runs the module end-to-end against an
  ephemeral stdlib HTTP server on a real socket to close that gap.
"""

from __future__ import annotations

import base64
import json
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from public_scripts import apply_queue_policy
from public_scripts.apply_queue_policy import PolicyApplyError
from tests.public_scripts.apply_queue_policy.fake_broker import (
    DLQ_POLICY_PATH,
    EXPECTED_DLQ_POLICY,
    EXPECTED_POLICY,
    PASSWORD,
    POLICIES_PATH,
    POLICY_PATH,
    USERNAME,
    VHOST,
    broker_dlq_policy,
    broker_policy,
)


@dataclass
class _WireRequest:
    """What actually came off the socket, as the server read it."""

    method: str
    path: str
    headers: dict
    body: bytes


class _RecordingHandler(BaseHTTPRequestHandler):
    # HTTP/1.1 with an explicit content-length on every reply, so the connection
    # stays keep-alive. A close after each response would leave urllib3 holding
    # a stale pooled connection for the PUT that follows the GET, and the module
    # runs the pool with `retries=False` -- it would surface as an intermittent
    # transport error rather than a test failure worth reading.
    protocol_version = "HTTP/1.1"

    def _record_and_reply(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.requests.append(
            _WireRequest(self.command, self.path, dict(self.headers), body)
        )
        payload = self.server.payloads.get(self.command, b"")
        self.send_response(self.server.statuses[self.command])
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _record_and_reply
    do_PUT = _record_and_reply

    def log_message(self, *args) -> None:
        """Silence the per-request stderr line; the assertions are the output."""


class _RecordingServer(ThreadingHTTPServer):
    """An ephemeral management API on a real socket.

    Bound to port 0 so `pytest-xdist` workers cannot collide on a fixed port.
    """

    daemon_threads = True

    def __init__(self, statuses: dict[str, int], payloads: dict[str, bytes]):
        super().__init__(("127.0.0.1", 0), _RecordingHandler)
        self.statuses = statuses
        self.payloads = payloads
        self.requests: list[_WireRequest] = []

    @property
    def base_url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def methods(self) -> list[str]:
        return [request.method for request in self.requests]

    def received(self, method: str) -> _WireRequest:
        matching = [request for request in self.requests if request.method == method]
        assert matching, f"no {method} arrived; the server saw {self.methods}"
        return matching[0]


@pytest.fixture
def live_management_api(policy_env):
    """Start a real HTTP server and point the module's environment at it.

    By default its list GET answers 200 with an empty list, as for a vhost
    holding none of these policies, and its PUTs answer 204.
    """
    servers: list[_RecordingServer] = []

    def _start(
        *, statuses: dict | None = None, payloads: dict | None = None
    ) -> _RecordingServer:
        server = _RecordingServer(
            {"GET": 200, "PUT": 204, **(statuses or {})},
            {"GET": b"[]", **(payloads or {})},
        )
        servers.append(server)
        # A short poll interval keeps teardown's `shutdown()` from waiting out
        # the 0.5 s default.
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        policy_env.setenv("QUEUE_POLICY_MANAGEMENT_URL", server.base_url)
        # The URI is also where the stock render's vhost comes from. Same host
        # and `VHOST`, so the policy lands on `POLICY_PATH` and nothing here is
        # testing the host-mismatch warning by accident.
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", f"amqps://127.0.0.1/{VHOST}")
        return server

    yield _start

    for server in servers:
        server.shutdown()
        server.server_close()


class TestAgainstALiveManagementApi:
    """One end-to-end pass over the REAL transport, on a real socket.

    Every other test in this package replaces `pool.request`, which means the whole
    urllib3 boundary is assumed rather than exercised: a URL assembled into
    something urllib3 parses differently, a credential that never became a
    header, a body that was never encoded, or a response whose status the module
    reads off the wrong attribute would all sail through them. None of that is
    hypothetical -- it is precisely the layer the fake removes.

    Plain HTTP, not TLS: `_pool_manager`'s certificate settings are already
    pinned directly in `TestPoolManager`, and standing up a certificate
    authority here would buy a slower, flakier test for a claim that is already
    made. What this class adds is that the request the module builds survives an
    actual socket round trip.
    """

    def test_the_write_arrives_at_the_policy_path(self, live_management_api):
        server = live_management_api()

        apply_queue_policy.apply_policy()

        assert server.received("PUT").path == POLICY_PATH

    def test_the_write_carries_the_basic_auth_credential(self, live_management_api):
        server = live_management_api()

        apply_queue_policy.apply_policy()

        header = server.received("PUT").headers["authorization"]
        encoded = header.split(" ", 1)[1]
        assert base64.b64decode(encoded).decode() == f"{USERNAME}:{PASSWORD}"

    def test_the_write_declares_a_json_content_type(self, live_management_api):
        server = live_management_api()

        apply_queue_policy.apply_policy()

        assert server.received("PUT").headers["content-type"] == "application/json"

    def test_the_body_arrives_as_the_whole_policy(self, live_management_api):
        server = live_management_api()

        apply_queue_policy.apply_policy()

        assert json.loads(server.received("PUT").body) == EXPECTED_POLICY

    def test_the_read_precedes_the_write(self, live_management_api):
        server = live_management_api()

        apply_queue_policy.apply_policy()

        assert server.methods == ["GET", "PUT"]

    def test_an_unchanged_policy_read_off_the_wire_skips_the_write(
        self, live_management_api
    ):
        # The comparison runs on bytes the module decoded itself here, rather
        # than on a dict handed straight to it.
        server = live_management_api(
            statuses={"GET": 200},
            payloads={"GET": json.dumps([broker_policy()]).encode()},
        )

        apply_queue_policy.apply_policy()

        assert server.methods == ["GET"]

    def test_a_rejected_write_raises(self, live_management_api):
        server = live_management_api(statuses={"PUT": 403})

        with pytest.raises(PolicyApplyError, match="HTTP 403"):
            apply_queue_policy.apply_policy()

        assert server.methods == ["GET", "PUT"]

    def test_the_exit_code_is_zero_over_the_real_transport(self, live_management_api):
        live_management_api()

        assert apply_queue_policy.main() == 0

    def test_the_read_arrives_at_the_policies_list_path(self, live_management_api):
        server = live_management_api()

        apply_queue_policy.apply_policy()

        assert server.received("GET").path == POLICIES_PATH

    def test_both_writes_arrive_at_their_policy_paths(
        self, live_management_api, dead_letter_env
    ):
        server = live_management_api()

        apply_queue_policy.apply_policy()

        assert [r.path for r in server.requests if r.method == "PUT"] == [
            POLICY_PATH,
            DLQ_POLICY_PATH,
        ]

    def test_the_dead_letter_body_arrives_as_the_whole_policy(
        self, live_management_api, dead_letter_env
    ):
        server = live_management_api()

        apply_queue_policy.apply_policy()

        puts = [r for r in server.requests if r.method == "PUT"]
        assert json.loads(puts[1].body) == EXPECTED_DLQ_POLICY

    def test_both_policies_unchanged_off_the_wire_skips_both_writes(
        self, live_management_api, dead_letter_env
    ):
        listed = [broker_policy(), broker_dlq_policy()]
        server = live_management_api(
            statuses={"GET": 200}, payloads={"GET": json.dumps(listed).encode()}
        )

        apply_queue_policy.apply_policy()

        assert server.methods == ["GET"]

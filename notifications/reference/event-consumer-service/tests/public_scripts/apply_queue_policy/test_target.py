# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The vhost the policies target, and its cross-check.

The claim pinned here:

- **The vhost: derived by default, cross-checked when pinned.** "Applied
  successfully to the wrong vhost" is otherwise silent: the PUT succeeds, the
  Job goes green, and no queue is ever bounded. The stock render sets no vhost,
  so the policy goes to the vhost in the service's own AMQP URI, parsed the way
  the AMQP client parses it; with neither a vhost nor a URI the Job must fail
  before any request. A pinned vhost that disagrees with the URI must abort
  before any request too. A HOST mismatch, by contrast, is legitimate on a
  managed broker and may only warn. The URI carries the service's credential,
  so none of these paths may put it in a log line or an error.
"""

from __future__ import annotations

import logging

import pytest

from public_scripts import apply_queue_policy
from public_scripts.apply_queue_policy import PolicyApplyError
from tests.public_scripts.apply_queue_policy.fake_broker import (
    MANAGEMENT_URL,
    POLICY_NAME,
    SERVICE_URI,
    SERVICE_USERINFO,
    VHOST,
)

# A vhost that differs from `VHOST`, so a test can tell "taken from the URI"
# apart from "left over from the defaults".
URI_VHOST = "tenant-b"

# A URI `urllib.parse.urlsplit` rejects. The fullwidth solidus (U+FF0F) turns
# into `/` under NFKC normalization, and the resulting ValueError QUOTES the
# netloc, userinfo included -- so this shape is the one that shows whether the
# parser's own message leaks into the module's error text.
MALFORMED_SERVICE_URI = f"amqps://{SERVICE_USERINFO}broker／example.com/{VHOST}"


class TestParseAmqpUri:
    """The vhost the service's AMQP URI actually addresses.

    With no explicit vhost this result IS where the policy lands, so it has to
    agree with the vhost the service's AMQP client connects to.
    """

    @pytest.mark.parametrize(
        "uri, expected",
        [
            ("amqps://user:pw@host/events", "events"),
            # A vhost containing `/` is percent-encoded in the URI.
            ("amqps://user:pw@host/%2Fprod", "/prod"),
            # No path at all means the default vhost.
            ("amqp://user:pw@host:5672", "/"),
            ("amqp://user:pw@host:5672/", "/"),
            # Exactly ONE leading `/` is the path separator; the rest is the
            # vhost name, as the service's AMQP client reads it. Stripping every
            # leading `/` would aim a derived policy at the vhost `prod` instead.
            ("amqps://broker.example.com//prod", "/prod"),
        ],
        ids=["plain", "percent_encoded", "no_path", "empty_path", "double_slash"],
    )
    def test_returns_the_decoded_vhost(self, uri, expected):
        assert apply_queue_policy.parse_amqp_uri(uri)[1] == expected

    def test_returns_the_host(self):
        host, _ = apply_queue_policy.parse_amqp_uri(SERVICE_URI)

        assert host == "broker.example.com"


class TestCrossCheckTarget:
    """A policy aimed at a vhost the service never uses must not be applied."""

    def test_matching_vhost_passes(self):
        assert apply_queue_policy.cross_check_target(VHOST, MANAGEMENT_URL) is None

    def test_mismatched_vhost_raises(self, policy_env):
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", "amqps://broker/other-vhost")

        with pytest.raises(PolicyApplyError, match="vhost mismatch"):
            apply_queue_policy.cross_check_target(VHOST, MANAGEMENT_URL)

    def test_mismatch_names_the_value_to_fix(self, policy_env):
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", "amqps://broker/other-vhost")

        with pytest.raises(PolicyApplyError, match="policyHook.managementApi.vhost"):
            apply_queue_policy.cross_check_target(VHOST, MANAGEMENT_URL)

    def test_mismatch_offers_leaving_the_vhost_empty(self, policy_env):
        # Now that the vhost is optional, the simplest fix for a mismatch is
        # to stop pinning it at all, and the message has to say so.
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", "amqps://broker/other-vhost")

        with pytest.raises(PolicyApplyError, match="leave it empty"):
            apply_queue_policy.cross_check_target(VHOST, MANAGEMENT_URL)

    def test_malformed_service_uri_raises_a_named_error(self, policy_env):
        # A bare ValueError would escape `main()`'s handler, crash the Job with
        # a traceback instead of a diagnosis, and skip the exit code contract.
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", MALFORMED_SERVICE_URI)

        with pytest.raises(PolicyApplyError, match="OMNI_EVENTS_RABBITMQ_URI"):
            apply_queue_policy.cross_check_target(VHOST, MANAGEMENT_URL)

    def test_malformed_service_uri_error_excludes_the_credential(self, policy_env):
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", MALFORMED_SERVICE_URI)

        with pytest.raises(PolicyApplyError) as excinfo:
            apply_queue_policy.cross_check_target(VHOST, MANAGEMENT_URL)

        assert SERVICE_USERINFO not in str(excinfo.value)

    def test_differing_host_is_accepted(self, policy_env):
        # A managed broker legitimately serves its management API from a
        # different hostname than its AMQP endpoint.
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", f"amqps://amqp.internal/{VHOST}")

        assert (
            apply_queue_policy.cross_check_target(VHOST, "https://mgmt.example.com")
            is None
        )

    def test_differing_host_warns(self, policy_env, caplog):
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", f"amqps://amqp.internal/{VHOST}")

        apply_queue_policy.cross_check_target(VHOST, "https://mgmt.example.com")

        assert "amqp.internal" in caplog.text

    def test_absent_service_uri_skips_the_check(self, policy_env):
        policy_env.delenv("OMNI_EVENTS_RABBITMQ_URI")

        assert (
            apply_queue_policy.cross_check_target("any-vhost", MANAGEMENT_URL) is None
        )

    def test_absent_service_uri_warns(self, policy_env, caplog):
        policy_env.delenv("OMNI_EVENTS_RABBITMQ_URI")

        apply_queue_policy.cross_check_target("any-vhost", MANAGEMENT_URL)

        assert "OMNI_EVENTS_RABBITMQ_URI" in caplog.text


def _uri_with_vhost(path: str) -> str:
    """The service's AMQP URI, with the given (already encoded) path."""
    return f"amqps://{SERVICE_USERINFO}broker.example.com{path}"


def _policy_url_for(quoted_vhost: str) -> str:
    return f"{MANAGEMENT_URL}/api/policies/{quoted_vhost}/{POLICY_NAME}"


class TestResolveVhost:
    """Where the policy lands when ``QUEUE_POLICY_VHOST`` is or is not set.

    The chart omits ``QUEUE_POLICY_VHOST`` unless ``policyHook.managementApi
    .vhost`` is set, and then the vhost comes from the service's own AMQP URI --
    the vhost its queues actually live on. A pinned vhost still wins (and is
    cross-checked against that URI in ``TestCrossCheckTarget``). With neither
    there is nothing safe to target, so the Job has to fail before any request
    rather than guess.
    """

    def test_unset_vhost_is_taken_from_the_service_uri(self, policy_env):
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", _uri_with_vhost(f"/{URI_VHOST}"))

        assert apply_queue_policy.resolve_vhost() == URI_VHOST

    def test_the_read_targets_the_uris_vhost(self, broker, policy_env):
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", _uri_with_vhost(f"/{URI_VHOST}"))
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.call("GET").url == f"{MANAGEMENT_URL}/api/policies/{URI_VHOST}"

    def test_the_write_targets_the_uris_vhost(self, broker, policy_env):
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", _uri_with_vhost(f"/{URI_VHOST}"))
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.call("PUT").url == _policy_url_for(URI_VHOST)

    @pytest.mark.parametrize("blank", ["", "  "], ids=["empty", "whitespace"])
    def test_a_blank_vhost_counts_as_unset(self, policy_env, blank):
        # The chart's `with` drops "" and null, but a whitespace-only value
        # still renders a row. Either way the vhost must still be derived,
        # not sent as a blank path segment.
        policy_env.setenv("QUEUE_POLICY_VHOST", blank)
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", _uri_with_vhost(f"/{URI_VHOST}"))

        assert apply_queue_policy.resolve_vhost() == URI_VHOST

    @pytest.mark.parametrize(
        "path, quoted_vhost",
        [
            # No vhost in the URI is the default vhost `/`, which has to be
            # percent-encoded or it opens a second path segment.
            ("", "%2F"),
            ("/", "%2F"),
            # The vhost `/prod`, encoded in the URI and re-encoded on the wire.
            ("/%2Fprod", "%2Fprod"),
        ],
        ids=["no_path", "bare_slash", "encoded_slash"],
    )
    def test_the_derived_vhost_is_percent_encoded_on_the_wire(
        self, broker, policy_env, path, quoted_vhost
    ):
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", _uri_with_vhost(path))
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.call("PUT").url == _policy_url_for(quoted_vhost)

    def test_a_pinned_vhost_wins_over_the_uri(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_VHOST", "notifications")
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", _uri_with_vhost(f"/{URI_VHOST}"))

        assert apply_queue_policy.resolve_vhost() == "notifications"

    def test_a_pinned_vhost_works_without_the_uri(self, broker, policy_env):
        # A hand-run Job may carry no service URI. A pinned vhost is enough to
        # target; only the cross-check is skipped (with a warning).
        policy_env.setenv("QUEUE_POLICY_VHOST", "notifications")
        policy_env.delenv("OMNI_EVENTS_RABBITMQ_URI")
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.call("PUT").url == _policy_url_for("notifications")

    def test_the_derivation_is_logged_with_the_vhost(self, policy_env, caplog):
        # The pod log is the only place an operator can see which vhost the
        # Job picked when they never named one.
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", _uri_with_vhost(f"/{URI_VHOST}"))

        with caplog.at_level(logging.INFO, logger="apply_queue_policy"):
            apply_queue_policy.resolve_vhost()

        assert repr(URI_VHOST) in caplog.text

    def test_the_derivation_log_excludes_the_credential(self, policy_env, caplog):
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", _uri_with_vhost(f"/{URI_VHOST}"))

        with caplog.at_level(logging.INFO, logger="apply_queue_policy"):
            apply_queue_policy.resolve_vhost()

        assert SERVICE_USERINFO not in caplog.text

    def test_a_pinned_vhost_logs_no_derivation(self, policy_env, caplog):
        # The URI names a different vhost, and a derivation line names the vhost
        # it picked, so one would show up here however the rest is worded.
        policy_env.setenv("QUEUE_POLICY_VHOST", "notifications")
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", _uri_with_vhost(f"/{URI_VHOST}"))

        with caplog.at_level(logging.INFO, logger="apply_queue_policy"):
            apply_queue_policy.resolve_vhost()

        assert repr(URI_VHOST) not in caplog.text


# Both ways the service URI can be missing: no row at all, or a blank value.
NO_SERVICE_URI = [None, "", "  "]
NO_SERVICE_URI_IDS = ["absent", "empty", "whitespace"]


@pytest.mark.parametrize(
    "no_service_uri", NO_SERVICE_URI, ids=NO_SERVICE_URI_IDS, indirect=True
)
class TestNoVhostAndNoServiceUri:
    """With neither a vhost nor a URI, the Job fails before any request."""

    @pytest.fixture(autouse=True)
    def no_service_uri(self, policy_env, request):
        if request.param is None:
            policy_env.delenv("OMNI_EVENTS_RABBITMQ_URI")
        else:
            policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", request.param)

    def test_raises_naming_the_vhost_variable(self):
        with pytest.raises(PolicyApplyError, match="QUEUE_POLICY_VHOST"):
            apply_queue_policy.resolve_vhost()

    def test_raises_naming_the_uri_variable(self):
        with pytest.raises(PolicyApplyError, match="OMNI_EVENTS_RABBITMQ_URI"):
            apply_queue_policy.resolve_vhost()

    def test_no_request_reaches_the_broker(self, broker):
        fake = broker()

        with pytest.raises(PolicyApplyError):
            apply_queue_policy.apply_policy()

        assert fake.calls == []

    def test_the_exit_code_is_non_zero(self, broker):
        broker()

        assert apply_queue_policy.main() == 1

    def test_the_reason_is_logged_at_error(self, broker, caplog):
        broker()

        with caplog.at_level(logging.ERROR, logger="apply_queue_policy"):
            apply_queue_policy.main()

        assert "Cannot determine the vhost" in caplog.text


class TestMalformedServiceUriOnTheDerivedPath:
    """An unparseable URI with no pinned vhost fails as a named, redacted error.

    The URI carries the service's AMQP credential, and ``urlsplit``'s own
    message can quote it, so only the variable's NAME may surface.
    """

    @pytest.fixture(autouse=True)
    def malformed_uri(self, policy_env):
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", MALFORMED_SERVICE_URI)

    def test_raises_naming_the_uri_variable(self):
        with pytest.raises(PolicyApplyError, match="OMNI_EVENTS_RABBITMQ_URI"):
            apply_queue_policy.resolve_vhost()

    def test_the_error_excludes_the_credential(self):
        with pytest.raises(PolicyApplyError) as excinfo:
            apply_queue_policy.resolve_vhost()

        assert SERVICE_USERINFO not in str(excinfo.value)

    def test_the_parser_error_is_not_chained(self):
        # A chained ValueError would carry the quoted netloc into any traceback
        # that logs the error with its cause.
        with pytest.raises(PolicyApplyError) as excinfo:
            apply_queue_policy.resolve_vhost()

        assert excinfo.value.__suppress_context__ is True

    def test_no_request_reaches_the_broker(self, broker):
        fake = broker()

        with pytest.raises(PolicyApplyError):
            apply_queue_policy.apply_policy()

        assert fake.calls == []

    def test_the_exit_code_is_non_zero(self, broker):
        broker()

        assert apply_queue_policy.main() == 1

    def test_the_logged_failure_excludes_the_credential(self, broker, caplog):
        broker()

        with caplog.at_level(logging.INFO, logger="apply_queue_policy"):
            apply_queue_policy.main()

        assert SERVICE_USERINFO not in caplog.text

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""How the applier fails, and the error and log text it composes.

The claims pinned here:

- **Fail-closed on the read, fail-loud on the write.** An unreadable existing
  policy still applies (better a redundant PUT than a missing policy), while a
  non-2xx PUT raises and takes the exit code -- and with it the Job and the
  release -- non-zero. (The fail-closed read is pinned in
  ``test_apply_policy.py``.)
- **Error and log text the script composes.** A failed call is described by
  its method, its URL without userinfo, query or fragment, and the transport
  error's class or the HTTP status, never urllib3's own text. A refused PUT
  quotes only the management API's ``error`` and ``reason`` fields, cut to a
  bound, or names the body's size. An unparseable management URL is refused
  by its variable name, never its value or the parser's message.
"""

from __future__ import annotations

import json
import logging

import pytest
import urllib3

from public_scripts import apply_queue_policy
from public_scripts.apply_queue_policy import PolicyApplyError, TransientPolicyError
from public_scripts import queue_policy_target
from tests.public_scripts.apply_queue_policy.fake_broker import (
    DLQ_POLICY_NAME,
    FakeResponse,
    POLICIES_URL,
    POLICY_NAME,
    POLICY_PATH,
    POLICY_URL,
    VHOST,
    broker_policy,
    listed,
    warning_messages,
)

# Read from the module rather than re-typed. The claim under test is that the
# decorator is actually WIRED to this budget and reraises once it is spent, not
# that the number happens to be 3 -- and the number itself is not free: it is
# sized against the Job's `activeDeadlineSeconds`, which
# `TestRetryBudgetFitsTheJobDeadline`, in
# `tests/helm/queue_policy_hook_template/test_retry_budget.py`, pins against the
# render.
RETRY_ATTEMPTS = apply_queue_policy._MAX_ATTEMPTS

# The management API's answer to a policy PUT it refuses: a JSON object whose
# `error` and `reason` say why, here a definition key it does not recognise.
_VALIDATION_REASON = 'Validation failed\n\n[<<"max-lenght">>] are not recognised'
_VALIDATION_REFUSAL = {"error": "bad_request", "reason": _VALIDATION_REASON}

# The text of an error raised by code other than the script's (urllib3's, or
# the URL parser's), which the script never passes on.
_FOREIGN_ERROR_TEXT = "sentinel-foreign-error-text"

# A management URL carrying a credential in its userinfo, which no error or
# log line may hold.
_URL_SECRET = "url-secret-pw"
_MANAGEMENT_URL_WITH_USERINFO = f"https://admin:{_URL_SECRET}@broker.example.com:15672"


class TestApplyPolicyFailsLoudly:
    """A cluster running without the bounds is the condition being prevented."""

    def test_rejected_put_raises(self, broker):
        broker(put=FakeResponse(403, b"insufficient permissions"))

        with pytest.raises(PolicyApplyError, match="HTTP 403"):
            apply_queue_policy.apply_policy()

    def test_rejected_put_surfaces_the_broker_response(self, broker):
        # The management API's error and reason fields say what was wrong
        # with the policy the operator configured, so the error carries them.
        broker(put=FakeResponse(400, _VALIDATION_REFUSAL))

        with pytest.raises(PolicyApplyError) as excinfo:
            apply_queue_policy.apply_policy()

        assert str(excinfo.value) == (
            f"PUT {POLICY_URL} returned HTTP 400: error 'bad_request', "
            f"reason {_VALIDATION_REASON!r}"
        )

    def test_a_rejected_put_with_a_non_json_body_reports_its_size(self, broker):
        body = b"user lacks the policymaker tag"
        broker(put=FakeResponse(403, body))

        with pytest.raises(PolicyApplyError) as excinfo:
            apply_queue_policy.apply_policy()

        assert str(excinfo.value) == (
            f"PUT {POLICY_URL} returned HTTP 403: "
            f"unparseable response ({len(body)} bytes)"
        )

    def test_a_forbidden_put_is_not_retried(self, broker):
        # 4xx other than 429 is a configuration error; retrying only delays the
        # failure past the Job's deadline.
        fake = broker(put=FakeResponse(403))

        with pytest.raises(PolicyApplyError):
            apply_queue_policy.apply_policy()

        assert fake.methods.count("PUT") == 1

    def test_persistent_server_error_raises_after_the_retries(self, broker):
        broker(put=FakeResponse(500))

        with pytest.raises(TransientPolicyError):
            apply_queue_policy.apply_policy()

    def test_persistent_server_error_exhausts_the_retry_budget(self, broker):
        fake = broker(put=FakeResponse(500))

        with pytest.raises(TransientPolicyError):
            apply_queue_policy.apply_policy()

        assert fake.methods.count("PUT") == RETRY_ATTEMPTS

    def test_a_transport_failure_is_retried_then_succeeds(self, broker):
        transport_error = urllib3.exceptions.HTTPError("no route")
        fake = broker(put=[transport_error, FakeResponse(204)])

        apply_queue_policy.apply_policy()

        assert fake.methods.count("PUT") == 2

    def test_vhost_mismatch_never_reaches_the_broker(self, broker, policy_env):
        # The cross-check has to run BEFORE any request, or a wrong-vhost PUT
        # lands and the Job still goes green. Only a PINNED vhost can mismatch;
        # without one the vhost is taken from the URI and always agrees.
        policy_env.setenv("QUEUE_POLICY_VHOST", VHOST)
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", "amqps://broker/other-vhost")
        fake = broker()

        with pytest.raises(PolicyApplyError, match="vhost mismatch"):
            apply_queue_policy.apply_policy()

        assert fake.calls == []

    def test_missing_management_url_raises(self, broker, policy_env):
        policy_env.delenv("QUEUE_POLICY_MANAGEMENT_URL")
        broker()

        with pytest.raises(PolicyApplyError, match="QUEUE_POLICY_MANAGEMENT_URL"):
            apply_queue_policy.apply_policy()

    def test_missing_credential_raises(self, broker, policy_env):
        policy_env.setenv("QUEUE_POLICY_MANAGEMENT_PASSWORD", "")
        broker()

        with pytest.raises(PolicyApplyError, match="QUEUE_POLICY_MANAGEMENT_PASSWORD"):
            apply_queue_policy.apply_policy()


class TestMain:
    """The exit code is what fails the Job and, through it, the Helm release."""

    def test_returns_zero_when_the_policy_is_applied(self, broker):
        broker()

        assert apply_queue_policy.main() == 0

    def test_returns_zero_when_the_policy_was_already_current(self, broker):
        broker(get=listed(broker_policy()))

        assert apply_queue_policy.main() == 0

    def test_returns_non_zero_when_the_broker_rejects_the_put(self, broker):
        broker(put=FakeResponse(403))

        assert apply_queue_policy.main() == 1

    def test_returns_non_zero_when_the_broker_stays_unavailable(self, broker):
        broker(put=FakeResponse(500))

        assert apply_queue_policy.main() == 1

    def test_returns_non_zero_on_a_vhost_mismatch(self, broker, policy_env):
        policy_env.setenv("QUEUE_POLICY_VHOST", VHOST)
        policy_env.setenv("OMNI_EVENTS_RABBITMQ_URI", "amqps://broker/other-vhost")
        broker()

        assert apply_queue_policy.main() == 1

    def test_returns_non_zero_on_incomplete_configuration(self, broker, policy_env):
        policy_env.delenv("QUEUE_POLICY_NAME")
        broker()

        assert apply_queue_policy.main() == 1

    def test_logs_the_failure_reason(self, broker, caplog):
        broker(put=FakeResponse(403))

        with caplog.at_level(logging.ERROR, logger="apply_queue_policy"):
            apply_queue_policy.main()

        assert "Failed to apply the event-queue policy" in caplog.text

    def test_logs_through_the_services_shared_logging_setup(self, broker, mocker):
        # The shared setup reads the line format and the service name from
        # the Job's OMNI_EVENTS_STRUCTURED_LOGGING and OMNI_EVENTS_SERVICE_NAME
        # rows, so the Job's lines follow the operator's choice. The Job never
        # traces, so its lines claim no trace context, and it logs at INFO.
        configure = mocker.patch.object(apply_queue_policy, "configure_logging")
        broker()

        apply_queue_policy.main()

        configure.assert_called_once_with(level="INFO", trace_context=False)


class TestAFailedWriteNamesItsPolicy:
    """The release fails on either PUT, and the error line says which policy
    failed, so an operator knows which one the broker is missing."""

    @pytest.fixture(autouse=True)
    def _dead_letter_rows(self, dead_letter_env):
        pass

    def test_a_failed_dead_letter_put_exits_non_zero(self, broker):
        broker(put=[FakeResponse(204), FakeResponse(403)])

        assert apply_queue_policy.main() == 1

    def test_a_failed_dead_letter_put_is_attributed_to_that_policy(self, broker):
        broker(put=[FakeResponse(204), FakeResponse(403)])

        with pytest.raises(PolicyApplyError) as excinfo:
            apply_queue_policy.apply_policy()

        assert excinfo.value.policy == (
            f"the dead-letter-queue policy {DLQ_POLICY_NAME!r}"
        )

    def test_a_failed_dead_letter_put_is_logged_against_that_policy(
        self, broker, caplog
    ):
        broker(put=[FakeResponse(204), FakeResponse(403)])

        with caplog.at_level(logging.ERROR, logger="apply_queue_policy"):
            apply_queue_policy.main()

        assert (
            f"Failed to apply the dead-letter-queue policy {DLQ_POLICY_NAME!r}: "
            in caplog.text
        )

    def test_a_dead_letter_put_that_stays_unavailable_is_attributed_to_it(self, broker):
        broker(put=[FakeResponse(204), FakeResponse(500)])

        with pytest.raises(TransientPolicyError) as excinfo:
            apply_queue_policy.apply_policy()

        assert excinfo.value.policy == (
            f"the dead-letter-queue policy {DLQ_POLICY_NAME!r}"
        )

    def test_a_failed_event_queue_put_is_attributed_to_that_policy(self, broker):
        broker(put=FakeResponse(403))

        with pytest.raises(PolicyApplyError) as excinfo:
            apply_queue_policy.apply_policy()

        assert excinfo.value.policy == f"the event-queue policy {POLICY_NAME!r}"

    def test_a_failed_event_queue_put_stops_before_the_dead_letter_put(self, broker):
        fake = broker(put=FakeResponse(403))

        with pytest.raises(PolicyApplyError):
            apply_queue_policy.apply_policy()

        assert fake.put_urls() == [POLICY_URL]


class TestMainAttributesEachFailure:
    """``main``'s error line names the policy a failure concerns, or both."""

    def test_a_missing_event_queue_name_is_attributed_to_that_policy(
        self, broker, policy_env, caplog
    ):
        policy_env.delenv("QUEUE_POLICY_NAME")
        broker()

        with caplog.at_level(logging.ERROR, logger="apply_queue_policy"):
            apply_queue_policy.main()

        assert "Failed to apply the event-queue policy: " in caplog.text

    def test_a_failure_concerning_both_names_both(self, broker, policy_env, caplog):
        # Found before either policy is built: a missing management URL.
        policy_env.delenv("QUEUE_POLICY_MANAGEMENT_URL")
        broker()

        with caplog.at_level(logging.ERROR, logger="apply_queue_policy"):
            apply_queue_policy.main()

        assert "Failed to apply the policies: " in caplog.text

    def test_a_failed_event_queue_put_names_the_policy(self, broker, caplog):
        broker(put=FakeResponse(403))

        with caplog.at_level(logging.ERROR, logger="apply_queue_policy"):
            apply_queue_policy.main()

        assert f"Failed to apply the event-queue policy {POLICY_NAME!r}: " in (
            caplog.text
        )


class TestDescribeRefusal:
    """A refused request is described by the management API's ``error`` and
    ``reason`` fields, each cut and quoted, or by the body's size alone; never
    by the raw body, and never by raising."""

    def test_both_fields_are_quoted(self):
        body = json.dumps({"error": "bad_request", "reason": "bad policy"}).encode()

        assert apply_queue_policy._describe_refusal(body) == (
            "error 'bad_request', reason 'bad policy'"
        )

    def test_one_field_is_quoted_alone(self):
        body = json.dumps({"reason": "bad policy"}).encode()

        assert apply_queue_policy._describe_refusal(body) == "reason 'bad policy'"

    def test_other_fields_are_left_out(self):
        body = json.dumps(
            {"error": "bad_request", "detail": _FOREIGN_ERROR_TEXT}
        ).encode()

        assert apply_queue_policy._describe_refusal(body) == "error 'bad_request'"

    def test_a_non_string_field_is_left_out(self):
        body = json.dumps({"error": "bad_request", "reason": ["bad"]}).encode()

        assert apply_queue_policy._describe_refusal(body) == "error 'bad_request'"

    def test_each_field_is_cut_to_the_limit(self):
        limit = apply_queue_policy._REFUSAL_FIELD_LIMIT
        body = json.dumps({"reason": "r" * (limit + 100)}).encode()

        assert apply_queue_policy._describe_refusal(body) == f"reason {'r' * limit!r}"

    @pytest.mark.parametrize(
        "body",
        [
            b"user lacks the policymaker tag " + _FOREIGN_ERROR_TEXT.encode(),
            json.dumps([{"error": "bad_request"}]).encode(),
            json.dumps({"error": 1, "reason": None}).encode(),
            json.dumps({"note": _FOREIGN_ERROR_TEXT}).encode(),
            b'{"error": ' + b"[" * 100_000 + b"]" * 100_000 + b"}",
            b"\xff\xfe not utf-8",
        ],
        ids=[
            "plain-text",
            "json-array",
            "non-string-fields",
            "neither-field",
            "nested-past-the-parser-limit",
            "undecodable",
        ],
    )
    def test_a_body_without_a_string_field_is_described_by_its_size(self, body):
        assert apply_queue_policy._describe_refusal(body) == (
            f"unparseable response ({len(body)} bytes)"
        )

    @pytest.mark.parametrize("body", [b"", None], ids=["empty", "none"])
    def test_no_body_is_described_as_zero_bytes(self, body):
        assert apply_queue_policy._describe_refusal(body) == (
            "unparseable response (0 bytes)"
        )


class TestLoggableUrl:
    """A URL in error or log text keeps its scheme, host, port and path, and
    drops its userinfo, query and fragment."""

    def test_drops_the_userinfo_query_and_fragment(self):
        url = f"{_MANAGEMENT_URL_WITH_USERINFO}{POLICY_PATH}?token={_URL_SECRET}#frag"

        assert apply_queue_policy._loggable_url(url) == POLICY_URL

    def test_leaves_a_url_without_them_unchanged(self):
        assert apply_queue_policy._loggable_url(POLICY_URL) == POLICY_URL

    def test_names_an_unparseable_url_as_such(self):
        url = f"https://admin:{_URL_SECRET}@broker／example.com{POLICY_PATH}"

        assert apply_queue_policy._loggable_url(url) == "<unparseable URL>"


# A management URL `urlsplit` rejects, whose ValueError quotes the netloc,
# userinfo included (see `MALFORMED_SERVICE_URI`).
_MALFORMED_MANAGEMENT_URL = f"https://admin:{_URL_SECRET}@broker／example.com:15672"


class TestManagementUrlHost:
    """The management URL's host, or a refusal that names only the variable:
    the URL and the parser's message can both hold the operator's userinfo."""

    def test_returns_the_host(self):
        host = queue_policy_target._management_url_host(_MANAGEMENT_URL_WITH_USERINFO)

        assert host == "broker.example.com"

    def test_an_invalid_url_is_refused_naming_the_variable(self):
        with pytest.raises(PolicyApplyError) as excinfo:
            queue_policy_target._management_url_host(_MALFORMED_MANAGEMENT_URL)

        assert str(excinfo.value) == (
            "QUEUE_POLICY_MANAGEMENT_URL is not a valid URL, so the management "
            "API cannot be addressed. Check policyHook.managementApi.baseUrl."
        )

    def test_the_refusal_chains_no_parser_error(self):
        with pytest.raises(PolicyApplyError) as excinfo:
            queue_policy_target._management_url_host(_MALFORMED_MANAGEMENT_URL)

        assert excinfo.value.__suppress_context__ is True

    def test_main_fails_on_an_invalid_url_before_any_request(self, broker, policy_env):
        policy_env.setenv("QUEUE_POLICY_MANAGEMENT_URL", _MALFORMED_MANAGEMENT_URL)
        fake = broker()

        exit_code = apply_queue_policy.main()

        assert (exit_code, fake.calls) == (1, [])

    def test_mains_error_for_an_invalid_url_holds_no_credential(
        self, broker, policy_env, module_logs
    ):
        policy_env.setenv("QUEUE_POLICY_MANAGEMENT_URL", _MALFORMED_MANAGEMENT_URL)
        broker()

        apply_queue_policy.main()

        assert _URL_SECRET not in module_logs.text


class TestTransportErrorText:
    """A failed management-API call is described by the script: the method,
    the URL without its userinfo, and the transport error's class or the HTTP
    status. Never urllib3's own text, which can quote the URL it was given,
    and never the URL's credential -- in the error, the retry WARNINGs, the
    read's WARNING or ``main``'s ERROR."""

    @pytest.fixture(autouse=True)
    def _url_with_userinfo(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_MANAGEMENT_URL", _MANAGEMENT_URL_WITH_USERINFO)

    @staticmethod
    def _transport_error():
        return urllib3.exceptions.NewConnectionError(
            None, f"{_FOREIGN_ERROR_TEXT} {_MANAGEMENT_URL_WITH_USERINFO}"
        )

    def test_a_failed_put_names_the_method_url_and_class(self, broker):
        broker(put=self._transport_error())

        with pytest.raises(TransientPolicyError) as excinfo:
            apply_queue_policy.apply_policy()

        assert str(excinfo.value) == f"PUT {POLICY_URL} failed (NewConnectionError)"

    def test_a_put_answered_with_a_server_error_names_the_status(self, broker):
        broker(put=FakeResponse(503))

        with pytest.raises(TransientPolicyError) as excinfo:
            apply_queue_policy.apply_policy()

        assert str(excinfo.value) == f"PUT {POLICY_URL} returned HTTP 503"

    def test_a_refused_put_names_the_url_without_its_userinfo(self, broker):
        broker(put=FakeResponse(400, _VALIDATION_REFUSAL))

        with pytest.raises(PolicyApplyError) as excinfo:
            apply_queue_policy.apply_policy()

        assert str(excinfo.value).startswith(f"PUT {POLICY_URL} returned HTTP 400: ")

    def test_the_retry_warnings_name_the_method_url_and_class(
        self, broker, module_logs
    ):
        broker(put=self._transport_error())

        apply_queue_policy.main()

        retries = [w for w in warning_messages(module_logs) if w.startswith("Retrying")]
        expected = f"PUT {POLICY_URL} failed (NewConnectionError)"
        assert [expected in w for w in retries] == [True] * (RETRY_ATTEMPTS - 1)

    def test_the_read_warning_names_the_method_url_and_class(self, broker, module_logs):
        broker(get=self._transport_error())

        apply_queue_policy.apply_policy()

        assert (
            f"Could not read the existing policies (GET {POLICIES_URL} failed "
            "(NewConnectionError)); applying every policy."
        ) in warning_messages(module_logs)

    def test_mains_error_names_the_method_url_and_class(self, broker, module_logs):
        broker(put=self._transport_error())

        apply_queue_policy.main()

        assert (
            f"Failed to apply the event-queue policy {POLICY_NAME!r}: "
            f"PUT {POLICY_URL} failed (NewConnectionError)"
        ) in [r.getMessage() for r in module_logs.records]

    @pytest.mark.parametrize("secret", [_FOREIGN_ERROR_TEXT, _URL_SECRET])
    def test_no_log_line_holds_the_transport_text_or_the_credential(
        self, broker, module_logs, secret
    ):
        broker(get=self._transport_error(), put=self._transport_error())

        apply_queue_policy.main()

        assert secret not in module_logs.text

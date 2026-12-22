# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the applier reads and writes at the management API.

The claim pinned here:

- **The read-before-write guard.** Applying a policy resets the ``expires`` idle
  clock on every matched queue. A deploy cadence shorter than ``expires`` would
  then keep abandoned queues alive forever and auto-reap would never fire, so an
  unchanged policy must produce the list GET and NO PUT. Because the comparison is over
  parsed JSON, key order must not matter -- a test drives that explicitly, since
  a naive string compare would pass every other test in this file and still
  re-PUT on every single deploy. The comparison is forgiving at exactly one
  level: unknown TOP-LEVEL fields the broker echoes back are ignored, while the
  ``definition`` object is matched key-for-key, so a hand-edited bound is a
  difference and gets reverted.

It also pins which of the two policies a run applies, and the fail-closed half
of the failure claim in ``test_failures.py``: an unreadable existing policy
still applies.
"""

from __future__ import annotations

import base64
import urllib.parse

import certifi
import pytest
import urllib3

from public_scripts import apply_queue_policy
from tests.public_scripts.apply_queue_policy.fake_broker import (
    DLQ_DELIVERY_LIMIT,
    DLQ_POLICY_PATH,
    EXPECTED_DEFINITION,
    EXPECTED_DLQ_POLICY,
    EXPECTED_POLICY,
    FakeResponse,
    MANAGEMENT_URL,
    PASSWORD,
    POLICIES_URL,
    POLICY_URL,
    USERNAME,
    broker_dlq_policy,
    broker_policy,
    listed,
)

DLQ_POLICY_URL = f"{MANAGEMENT_URL}{DLQ_POLICY_PATH}"


class TestApplyPolicySkipsAnUnchangedPolicy:
    """The read-before-write guard: an identical policy must NOT be re-PUT.

    The broker's current policies come from one list GET of the vhost; each
    is matched to the desired policy by name.

    A PUT resets every matched queue's `expires` idle clock, so re-applying on
    each deploy would keep abandoned queues alive indefinitely and auto-reap
    would never fire.
    """

    def test_no_put_is_issued(self, broker):
        fake = broker(get=listed(broker_policy()))

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET"]

    def test_key_order_does_not_count_as_a_difference(self, broker):
        # The comparison must be over parsed JSON. A string compare would pass
        # every other test here and still re-PUT on every deploy.
        shuffled_definition = dict(reversed(list(EXPECTED_DEFINITION.items())))
        existing = broker_policy(definition=shuffled_definition)
        fake = broker(get=listed(dict(reversed(list(existing.items())))))

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET"]

    def test_extra_broker_supplied_fields_do_not_force_a_reapply(self, broker):
        # The management API echoes back TOP-LEVEL fields that were never PUT
        # (`vhost`, `name`, and whatever a future release adds), so those are
        # ignored; counting them as differences would re-PUT on every deploy
        # after a broker upgrade. The tolerance stops at the top level --
        # inside `definition` the comparison is exact, which is what
        # TestDefinitionIsComparedExactly pins.
        existing = broker_policy(**{"some-future-broker-field": 1})
        fake = broker(get=listed(existing))

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET"]

    def test_the_read_lists_the_vhosts_policies(self, broker):
        fake = broker(get=listed(broker_policy()))

        apply_queue_policy.apply_policy()

        assert fake.call("GET").url == POLICIES_URL

    def test_a_policy_of_another_name_is_not_taken_for_it(self, broker):
        # Matched by name: an identical body stored under another name is a
        # different policy, and the chart's own one is still missing.
        fake = broker(get=listed(broker_policy(name="someone-elses-policy")))

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET", "PUT"]

    def test_the_policy_is_found_among_others(self, broker):
        other = broker_policy(name="someone-elses-policy", pattern="^x:")
        fake = broker(get=listed(other, broker_policy()))

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET"]


class TestDefinitionIsComparedExactly:
    """Inside ``definition`` the comparison is exact, in BOTH directions.

    The two levels have deliberately different semantics, and only one of them
    is forgiving: unknown TOP-LEVEL fields are ignored (the broker echoes them
    back and a future release will add more), while ``definition`` -- the
    bounds the chart actually declares -- must match key-for-key. A subset
    check there would let a hand-added `max-length-bytes` sit on the chart's own
    policy forever, and a superset check would let a bound the operator deleted
    stay deleted, in both cases with the hook Job reporting success.
    """

    def test_a_hand_added_definition_key_triggers_a_put(self, broker):
        hand_edited = dict(EXPECTED_DEFINITION, **{"max-length-bytes": 1048576})
        fake = broker(get=listed(broker_policy(definition=hand_edited)))

        apply_queue_policy.apply_policy()

        assert "PUT" in fake.methods

    def test_the_reapply_reverts_to_the_declared_definition(self, broker):
        # The chart's declared state wins: the hand-added key is not merged
        # forward, it is written away.
        hand_edited = dict(EXPECTED_DEFINITION, **{"max-length-bytes": 1048576})
        fake = broker(get=listed(broker_policy(definition=hand_edited)))

        apply_queue_policy.apply_policy()

        assert fake.sent_policy()["definition"] == EXPECTED_DEFINITION

    def test_a_missing_definition_key_triggers_a_put(self, broker):
        # The other direction: a bound the chart declares but the broker does
        # not carry. Nothing else notices -- the queues are simply unbounded.
        stripped = {
            key: value
            for key, value in EXPECTED_DEFINITION.items()
            if key != "max-length"
        }
        fake = broker(get=listed(broker_policy(definition=stripped)))

        apply_queue_policy.apply_policy()

        assert "PUT" in fake.methods

    def test_an_absent_definition_triggers_a_put(self, broker):
        fake = broker(get=listed(broker_policy(definition={})))

        apply_queue_policy.apply_policy()

        assert "PUT" in fake.methods


class TestApplyPolicyWritesWhenTheBrokerDiffers:
    """Absent, changed, or unreadable: the policy gets PUT."""

    def test_absent_policy_is_created(self, broker):
        fake = broker(get=listed())

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET", "PUT"]

    def test_changed_definition_triggers_a_put(self, broker):
        stale = dict(EXPECTED_DEFINITION, **{"max-length": 5})
        fake = broker(get=listed(broker_policy(definition=stale)))

        apply_queue_policy.apply_policy()

        assert "PUT" in fake.methods

    def test_changed_pattern_triggers_a_put(self, broker):
        fake = broker(get=listed(broker_policy(pattern="^other:")))

        apply_queue_policy.apply_policy()

        assert "PUT" in fake.methods

    def test_widened_apply_to_triggers_a_put(self, broker):
        fake = broker(get=listed(broker_policy(**{"apply-to": "queues"})))

        apply_queue_policy.apply_policy()

        assert "PUT" in fake.methods

    def test_a_single_policy_object_instead_of_a_list_triggers_a_put(self, broker):
        # The list endpoint answers with an array; any other shape is read as
        # "no policies", so the PUT still runs.
        fake = broker(get=FakeResponse(200, broker_policy()))

        apply_queue_policy.apply_policy()

        assert "PUT" in fake.methods

    def test_a_list_entry_that_is_not_a_policy_is_skipped(self, broker):
        fake = broker(get=listed("not-a-policy", {"no": "name"}, broker_policy()))

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET"]

    def test_malformed_existing_body_triggers_a_put(self, broker):
        fake = broker(get=FakeResponse(200, b"<html>not json</html>"))

        apply_queue_policy.apply_policy()

        assert "PUT" in fake.methods

    def test_unreadable_existing_policy_still_applies(self, broker):
        # Fail-closed on the read: a redundant PUT beats a missing policy.
        fake = broker(get=FakeResponse(503))

        apply_queue_policy.apply_policy()

        assert "PUT" in fake.methods

    def test_body_carries_the_whole_policy(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.sent_policy() == EXPECTED_POLICY

    def test_body_carries_the_priority_as_an_integer(self, broker, policy_env):
        policy_env.setenv("QUEUE_POLICY_PRIORITY", "7")
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.sent_policy()["priority"] == 7

    def test_body_omits_expires_when_it_is_unset(self, broker, policy_env):
        policy_env.delenv("QUEUE_POLICY_EXPIRES_MS")
        fake = broker()

        apply_queue_policy.apply_policy()

        assert "expires" not in fake.sent_policy()["definition"]

    def test_put_targets_the_policy_url(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.call("PUT").url == POLICY_URL

    def test_trailing_slash_on_the_base_url_does_not_double_up(
        self, broker, policy_env
    ):
        policy_env.setenv("QUEUE_POLICY_MANAGEMENT_URL", f"{MANAGEMENT_URL}/")
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.call("PUT").url == POLICY_URL


class TestApplyPolicyRequestHeaders:
    """The call carries a broker administrator credential; the wiring matters."""

    def test_credential_is_sent_as_basic_auth(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        encoded = fake.call("PUT").headers["authorization"].split(" ", 1)[1]
        assert base64.b64decode(encoded).decode() == f"{USERNAME}:{PASSWORD}"

    def test_body_is_declared_as_json(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.call("PUT").headers["content-type"] == "application/json"

    def test_the_read_is_authenticated_too(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        assert "authorization" in fake.call("GET").headers


class TestRequestBudget:
    """Every call is time-bounded, so a hung broker cannot outlast the Job.

    The Job's `activeDeadlineSeconds` (270 in the chart) is the outer bound, but
    it kills the pod rather than reporting anything useful. A request with no
    timeout would hang against a broker that accepts the connection and never
    answers, and the release would fail on the deadline with no diagnosis. That
    the per-call budget actually FITS inside the deadline is asserted against the
    render by `TestRetryBudgetFitsTheJobDeadline`, in
    `tests/helm/queue_policy_hook_template/test_retry_budget.py`.
    """

    def test_the_read_is_time_bounded(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.call("GET").timeout is apply_queue_policy._TIMEOUT

    def test_the_write_is_time_bounded(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.call("PUT").timeout is apply_queue_policy._TIMEOUT

    def test_the_dead_letter_write_is_time_bounded(self, broker, dead_letter_env):
        fake = broker()

        apply_queue_policy.apply_policy()

        put_timeouts = [c.timeout for c in fake.calls if c.method == "PUT"]
        assert put_timeouts[1] is apply_queue_policy._TIMEOUT

    def test_a_run_makes_no_more_calls_than_the_budget_counts(
        self, broker, dead_letter_env
    ):
        # The chart's deadline is sized against `_MAX_CALLS`. A run with both
        # policies missing makes every call there is; one more call than the
        # constant says would let the worst case outrun the deadline.
        fake = broker()

        apply_queue_policy.apply_policy()

        assert len(fake.calls) == apply_queue_policy._MAX_CALLS


class TestPoolManager:
    """TLS verification is never bypassed on a credential-bearing call."""

    def test_certificates_are_required(self):
        pool = apply_queue_policy._pool_manager()

        assert pool.connection_pool_kw["cert_reqs"] == "CERT_REQUIRED"

    def test_the_certifi_bundle_is_used(self):
        pool = apply_queue_policy._pool_manager()

        assert pool.connection_pool_kw["ca_certs"] == certifi.where()

    def test_urllib3_does_not_retry_underneath_tenacity(self):
        # urllib3's default `Retry(3)` would multiply tenacity's 3 attempts into
        # as many as 12 requests, each with its own timeout -- 144 s of connect
        # and read budget on a single call, which uses up more than half of the
        # Job's 270 s activeDeadlineSeconds before tenacity has even finished
        # the GET.
        # `retries=False` is normalized by PoolManager into a Retry whose
        # `total` is the False sentinel, which is what disables it.
        pool = apply_queue_policy._pool_manager()

        assert pool.connection_pool_kw["retries"].total is False


class TestPolicyUrlEncoding:
    """Names and vhosts that need escaping must not break out of the path."""

    @pytest.mark.parametrize(
        "vhost, service_path",
        [
            # The default vhost is a bare "/", which would otherwise open a
            # second path segment in the management URL.
            ("/", ""),
            ("/prod", "%2Fprod"),
            ("team a", "team%20a"),
        ],
        ids=["default", "slash", "space"],
    )
    def test_vhost_is_percent_encoded(self, broker, policy_env, vhost, service_path):
        # A pinned vhost, with a URI that agrees so the cross-check passes. The
        # derived path's encoding is pinned in `TestResolveVhost`.
        policy_env.setenv("QUEUE_POLICY_VHOST", vhost)
        policy_env.setenv(
            "OMNI_EVENTS_RABBITMQ_URI", f"amqps://broker.example.com/{service_path}"
        )
        fake = broker()

        apply_queue_policy.apply_policy()

        expected = urllib.parse.quote(vhost, safe="")
        assert f"/api/policies/{expected}/" in fake.call("PUT").url

    def test_policy_name_is_percent_encoded(self, broker, policy_env):
        policy_env.setenv("QUEUE_POLICY_NAME", "event queue/limits")
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.call("PUT").url.endswith("/event%20queue%2Flimits")


class TestWithoutTheDeadLetterPolicy:
    """With no ``QUEUE_POLICY_DLQ_NAME``, only the event-queue policy is applied.

    That is the render with ``policyHook.deadLetterPolicy.enabled: false``, and
    the event-queue policy's behaviour must be what it was before the
    dead-letter-queue policy existed. Every class above runs this way; these
    pin the shape of the run itself.
    """

    def test_one_read_and_one_write(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET", "PUT"]

    def test_the_only_write_is_the_event_queue_policy(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.put_urls() == [POLICY_URL]

    def test_a_dead_letter_policy_already_on_the_broker_is_left_alone(self, broker):
        # Disabling the policy never removes one the hook applied earlier.
        fake = broker(get=listed(broker_policy(), broker_dlq_policy(priority=0)))

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET"]


class TestApplyBothPolicies:
    """With the dead-letter rows present: one list GET, then a PUT for each
    policy that differs, the event-queue policy first."""

    @pytest.fixture(autouse=True)
    def _dead_letter_rows(self, dead_letter_env):
        pass

    def test_one_read_then_a_write_for_each_policy(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET", "PUT", "PUT"]

    def test_the_event_queue_policy_is_written_first(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.put_urls() == [POLICY_URL, DLQ_POLICY_URL]

    def test_the_dead_letter_body_carries_the_whole_policy(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.sent_policy_at(DLQ_POLICY_URL) == EXPECTED_DLQ_POLICY

    def test_the_event_queue_body_is_unchanged(self, broker):
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.sent_policy_at(POLICY_URL) == EXPECTED_POLICY

    def test_the_dead_letter_policy_shares_the_apply_to(self, broker, policy_env):
        # There is no apply-to of its own: both policies take the one row.
        policy_env.setenv("QUEUE_POLICY_APPLY_TO", "queues")
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.sent_policy_at(DLQ_POLICY_URL)["apply-to"] == "queues"

    def test_the_dead_letter_name_is_percent_encoded(self, broker, policy_env):
        policy_env.setenv("QUEUE_POLICY_DLQ_NAME", "dead letter/limits")
        fake = broker()

        apply_queue_policy.apply_policy()

        assert fake.put_urls()[1].endswith("/dead%20letter%2Flimits")

    def test_both_current_issues_no_put(self, broker):
        fake = broker(get=listed(broker_policy(), broker_dlq_policy()))

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET"]

    def test_only_a_differing_dead_letter_policy_is_written(self, broker):
        stale = broker_dlq_policy(definition={"delivery-limit": 20})
        fake = broker(get=listed(broker_policy(), stale))

        apply_queue_policy.apply_policy()

        assert fake.put_urls() == [DLQ_POLICY_URL]

    def test_only_a_differing_event_queue_policy_is_written(self, broker):
        stale = broker_policy(definition=dict(EXPECTED_DEFINITION, **{"max-length": 5}))
        fake = broker(get=listed(stale, broker_dlq_policy()))

        apply_queue_policy.apply_policy()

        assert fake.put_urls() == [POLICY_URL]

    def test_a_missing_dead_letter_policy_is_written(self, broker):
        fake = broker(get=listed(broker_policy()))

        apply_queue_policy.apply_policy()

        assert fake.put_urls() == [DLQ_POLICY_URL]

    def test_a_hand_added_overflow_on_the_dead_letter_policy_is_written_away(
        self, broker
    ):
        # The exact-definition comparison applies here too, and the one key
        # most worth reverting is overflow, which would replace drop-head.
        hand_edited = {
            "delivery-limit": DLQ_DELIVERY_LIMIT,
            "overflow": "reject-publish",
        }
        fake = broker(
            get=listed(broker_policy(), broker_dlq_policy(definition=hand_edited))
        )

        apply_queue_policy.apply_policy()

        assert fake.sent_policy_at(DLQ_POLICY_URL) == EXPECTED_DLQ_POLICY

    def test_a_changed_dead_letter_priority_is_written(self, broker):
        fake = broker(get=listed(broker_policy(), broker_dlq_policy(priority=0)))

        apply_queue_policy.apply_policy()

        assert fake.put_urls() == [DLQ_POLICY_URL]

    def test_a_failed_read_still_writes_both(self, broker):
        # Fail-closed on the read, for both policies.
        fake = broker(get=FakeResponse(503))

        apply_queue_policy.apply_policy()

        assert fake.put_urls() == [POLICY_URL, DLQ_POLICY_URL]

    def test_an_unknown_vhost_still_falls_through_to_the_puts(self, broker):
        # The list endpoint answers 404 for a vhost the broker does not have.
        # The read treats it like any failed read, and the PUTs then report
        # the real failure.
        fake = broker(get=FakeResponse(404))

        apply_queue_policy.apply_policy()

        assert fake.put_urls() == [POLICY_URL, DLQ_POLICY_URL]

    def test_a_read_that_never_connects_still_writes_both(self, broker):
        fake = broker(get=urllib3.exceptions.HTTPError("no route"))

        apply_queue_policy.apply_policy()

        assert fake.put_urls() == [POLICY_URL, DLQ_POLICY_URL]

    def test_returns_zero_when_both_are_applied(self, broker):
        broker()

        assert apply_queue_policy.main() == 0

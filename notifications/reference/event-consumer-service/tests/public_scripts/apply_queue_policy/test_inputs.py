# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The environment the hook reads, checked and built into its policies.

The claims pinned here (the package's other claims are in its sibling modules):

- **Two policies, the second optional.** The event-queue policy is always
  applied. The dead-letter-queue policy is applied only when its variables are
  present, and its absence leaves the event-queue policy's behaviour exactly as
  it was. Its definition is exactly ``delivery-limit`` plus the optional
  bounds that were supplied -- never ``overflow``, which on a quorum queue
  would replace the dead-letter queue's own ``drop-head``. Its refusals (a
  negative limit, a limit no higher than the event-queue limit, a zero
  optional bound, a name shared with the event-queue policy) land before any
  HTTP call, and every failure names the policy it concerns. (Which policies
  are applied is pinned in ``test_apply_policy.py``, and the failure naming in
  ``test_failures.py``.)
- **``expires`` omission vs. zero.** Absent or blank means ship no ``expires``
  key at all. An explicit ``0`` is forwarded rather than dropped, so the broker
  rejects it loudly instead of the operator silently getting a policy with the
  reaper switched off.
- **``consumer-timeout`` omission vs. a value below the floor.** Absent is the
  DEFAULT here and means ship no key at all, leaving the broker's own default in
  force. A value RabbitMQ documents as unsupported is refused rather than
  forwarded, because unlike ``expires`` the broker ACCEPTS it -- and then cancels
  every consumer on every durable queue.
- **The negative delivery-limit refusal, again, here.** The chart guards this at
  render time, but the chart is not the only way the hook runs:
  :mod:`public_scripts.apply_queue_policy` is a plain entrypoint that anything
  -- a debug pod, a hand-written Job, a future caller -- can start with its own
  environment. And the value is a landmine rather than a
  preference, so the refusal is duplicated deliberately and pinned on both sides.
"""

from __future__ import annotations

import logging
from typing import NamedTuple

import pytest

from public_scripts import apply_queue_policy
from public_scripts.apply_queue_policy import PolicyApplyError
from tests.public_scripts.apply_queue_policy.fake_broker import (
    DLQ_DELIVERY_LIMIT,
    DLQ_POLICY_NAME,
    EXPECTED_DEFINITION,
    POLICY_NAME,
)

# RabbitMQ's documented hard floor for `consumer-timeout`, and one below it.
CONSUMER_TIMEOUT_FLOOR_MS = 60000
BELOW_CONSUMER_TIMEOUT_FLOOR_MS = CONSUMER_TIMEOUT_FLOOR_MS - 1


class TestBuildDefinition:
    """The policy definition body assembled from the environment."""

    def test_carries_every_bound_from_the_environment(self):
        assert apply_queue_policy.build_definition() == EXPECTED_DEFINITION

    def test_omits_expires_when_the_variable_is_absent(self, policy_env):
        policy_env.delenv("QUEUE_POLICY_EXPIRES_MS")

        assert "expires" not in apply_queue_policy.build_definition()

    def test_omits_expires_when_the_variable_is_blank(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_EXPIRES_MS", "")

        assert "expires" not in apply_queue_policy.build_definition()

    def test_leaves_the_other_bounds_intact_without_expires(self, policy_env):
        policy_env.delenv("QUEUE_POLICY_EXPIRES_MS")

        assert apply_queue_policy.build_definition()["message-ttl"] == 86400000

    def test_forwards_an_explicit_zero_expires(self, policy_env):
        # Deliberate: the broker rejects a zero `expires`, and that loud
        # rejection is preferable to silently shipping no reaper at all.
        policy_env.setenv("QUEUE_POLICY_EXPIRES_MS", "0")

        assert apply_queue_policy.build_definition()["expires"] == 0

    def test_rejects_a_non_integer_bound(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_MAX_LENGTH", "1e5")

        with pytest.raises(PolicyApplyError, match="must be an integer"):
            apply_queue_policy.build_definition()

    def test_rejects_a_missing_bound(self, policy_env):
        policy_env.delenv("QUEUE_POLICY_OVERFLOW")

        with pytest.raises(PolicyApplyError, match="must be set and non-empty"):
            apply_queue_policy.build_definition()

    def test_omits_consumer_timeout_when_the_variable_is_absent(self):
        # The DEFAULT, and the one that matters: with no `consumer-timeout` key
        # the broker's own default stays in force. Shipping a key here on a
        # stock render would silently retune the ack timeout on every queue the
        # policy matches.
        assert "consumer-timeout" not in apply_queue_policy.build_definition()

    def test_omits_consumer_timeout_when_the_variable_is_blank(self, policy_env):
        # A blank is what a hand-written Job or a blanked-out values entry
        # produces. It must read as "omit", not as a 0 the broker would accept
        # and then use to cancel every consumer it has.
        policy_env.setenv("QUEUE_POLICY_CONSUMER_TIMEOUT_MS", "")

        assert "consumer-timeout" not in apply_queue_policy.build_definition()

    def test_leaves_the_other_bounds_intact_without_consumer_timeout(self):
        # Omission must be surgical: the rest of the policy still ships.
        assert apply_queue_policy.build_definition() == EXPECTED_DEFINITION

    def test_carries_the_consumer_timeout_when_it_is_set(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_CONSUMER_TIMEOUT_MS", "300000")

        assert apply_queue_policy.build_definition()["consumer-timeout"] == 300000


class TestConsumerTimeoutRefusal:
    """A consumer-timeout below RabbitMQ's floor is refused here, not shipped.

    The chart guards this at render time, but the hook is a plain entrypoint
    that anything -- a debug pod, a hand-written Job, a future caller -- can
    start with its own environment. And the value is a landmine rather than a
    preference: RabbitMQ documents anything under 60000 ms as unsupported but
    does NOT reject it, so a plain typo of `0` applies cleanly and then cancels
    every consumer on every durable queue the instant it takes a delivery -- a
    permanent kill/reconnect loop across all clients, with this fail-closed
    script still reporting success. Nothing downstream would catch it.

    Only the upstream hard floor is enforced. The softer ">= 300000 (5 minutes)"
    recommendation stays guidance, because the safe value depends on client
    per-message processing time this script cannot see -- so 60000 must still be
    accepted.
    """

    def test_a_zero_consumer_timeout_is_rejected(self, policy_env):
        # The reachable typo, and the worst value in the range.
        policy_env.setenv("QUEUE_POLICY_CONSUMER_TIMEOUT_MS", "0")

        with pytest.raises(PolicyApplyError, match="must be >= 60000"):
            apply_queue_policy.build_definition()

    def test_one_millisecond_below_the_floor_is_rejected(self, policy_env):
        # The boundary: the guard is a range check, so an off-by-one here is
        # what lets an unsupported value through.
        policy_env.setenv(
            "QUEUE_POLICY_CONSUMER_TIMEOUT_MS", str(BELOW_CONSUMER_TIMEOUT_FLOOR_MS)
        )

        with pytest.raises(PolicyApplyError, match="must be >= 60000"):
            apply_queue_policy.build_definition()

    def test_the_floor_itself_is_accepted(self, policy_env):
        # The other side of the same boundary, and the reason the check stops
        # at the hard floor: 60000 is below the recommended 300000 and is still
        # the operator's call to make.
        policy_env.setenv(
            "QUEUE_POLICY_CONSUMER_TIMEOUT_MS", str(CONSUMER_TIMEOUT_FLOOR_MS)
        )

        definition = apply_queue_policy.build_definition()

        assert definition["consumer-timeout"] == CONSUMER_TIMEOUT_FLOOR_MS

    def test_the_refusal_names_the_variable(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_CONSUMER_TIMEOUT_MS", "0")

        with pytest.raises(PolicyApplyError, match="QUEUE_POLICY_CONSUMER_TIMEOUT_MS"):
            apply_queue_policy.build_definition()

    def test_the_refusal_says_what_a_low_value_does(self, policy_env):
        # Without the reason, the floor reads as an arbitrary ban and the next
        # operator reaches for a way around it.
        policy_env.setenv("QUEUE_POLICY_CONSUMER_TIMEOUT_MS", "0")

        with pytest.raises(PolicyApplyError, match="cancels healthy consumers"):
            apply_queue_policy.build_definition()

    def test_the_refusal_points_at_the_sizing_input(self, policy_env):
        # "Pick a bigger number" is not actionable on its own; the prefetch
        # count is the half of the sizing the operator cannot guess.
        policy_env.setenv("QUEUE_POLICY_CONSUMER_TIMEOUT_MS", "0")

        with pytest.raises(PolicyApplyError, match="durable_consumer_prefetch_count"):
            apply_queue_policy.build_definition()

    def test_no_request_reaches_the_broker(self, broker, policy_env):
        # The refusal has to land BEFORE any HTTP call: a policy PUT rolled
        # back afterwards is not equivalent, because the damaging policy exists
        # in the broker in between.
        policy_env.setenv("QUEUE_POLICY_CONSUMER_TIMEOUT_MS", "0")
        fake = broker()

        with pytest.raises(PolicyApplyError):
            apply_queue_policy.apply_policy()

        assert fake.calls == []

    def test_the_exit_code_is_non_zero(self, broker, policy_env):
        policy_env.setenv("QUEUE_POLICY_CONSUMER_TIMEOUT_MS", "0")
        broker()

        assert apply_queue_policy.main() == 1

    def test_the_reason_is_logged_at_error(self, broker, policy_env, caplog):
        # The Job's pod log is the only place an operator can read this from.
        policy_env.setenv("QUEUE_POLICY_CONSUMER_TIMEOUT_MS", "0")
        broker()

        with caplog.at_level(logging.ERROR, logger="apply_queue_policy"):
            apply_queue_policy.main()

        assert "cancels healthy consumers" in caplog.text


class TestDeliveryLimitRefusal:
    """A negative delivery-limit is refused here too, not only by the chart.

    On RabbitMQ 4.0.5-4.1.4 a matching `delivery-limit: -1` makes the
    policy-repair tick rewrite the queue config every 5 s (rabbitmq-server#14202),
    which resets the `expires` idle clock -- so no queue ever auto-reaps and the
    whole point of the policy is silently lost. The chart refuses the value at
    render time, but the hook is a plain entrypoint that anything can run with
    its own environment, and nothing downstream would catch it: the broker
    accepts the policy and the Job reports success.

    The refusal has to land BEFORE any HTTP call. A policy PUT that is rolled
    back afterwards is not equivalent -- the damaging policy exists in the
    broker in between, and the rollback is exactly what fails if the process
    dies.
    """

    def test_a_negative_delivery_limit_is_rejected(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_DELIVERY_LIMIT", "-1")

        with pytest.raises(PolicyApplyError, match="must be >= 0"):
            apply_queue_policy.build_definition()

    def test_the_refusal_names_the_variable(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_DELIVERY_LIMIT", "-1")

        with pytest.raises(PolicyApplyError, match="QUEUE_POLICY_DELIVERY_LIMIT"):
            apply_queue_policy.build_definition()

    def test_the_refusal_cites_the_expires_reset(self, policy_env):
        # Without the reason, -1 reads as an arbitrary ban and the next operator
        # reaches for a way around it.
        policy_env.setenv("QUEUE_POLICY_DELIVERY_LIMIT", "-1")

        with pytest.raises(PolicyApplyError, match="expires idle clock"):
            apply_queue_policy.build_definition()

    def test_zero_is_accepted(self, policy_env):
        # The boundary: >= 0 is the rule, and 0 is legal (if drastic).
        policy_env.setenv("QUEUE_POLICY_DELIVERY_LIMIT", "0")

        assert apply_queue_policy.build_definition()["delivery-limit"] == 0

    def test_no_request_reaches_the_broker(self, broker, policy_env):
        policy_env.setenv("QUEUE_POLICY_DELIVERY_LIMIT", "-1")
        fake = broker()

        with pytest.raises(PolicyApplyError):
            apply_queue_policy.apply_policy()

        assert fake.calls == []

    def test_the_exit_code_is_non_zero(self, broker, policy_env):
        policy_env.setenv("QUEUE_POLICY_DELIVERY_LIMIT", "-1")
        broker()

        assert apply_queue_policy.main() == 1

    def test_the_reason_is_logged_at_error(self, broker, policy_env, caplog):
        # The Job's pod log is the only place an operator can read this from.
        policy_env.setenv("QUEUE_POLICY_DELIVERY_LIMIT", "-1")
        broker()

        with caplog.at_level(logging.ERROR, logger="apply_queue_policy"):
            apply_queue_policy.main()

        assert "expires idle clock" in caplog.text


class TestBuildDeadLetterDefinition:
    """The dead-letter-queue policy's definition: ``delivery-limit``, plus only
    the optional bounds that were supplied."""

    @pytest.fixture(autouse=True)
    def _dead_letter_rows(self, dead_letter_env):
        pass

    def test_carries_only_the_delivery_limit_by_default(self):
        definition = apply_queue_policy.build_dead_letter_definition(10)

        assert definition == {"delivery-limit": DLQ_DELIVERY_LIMIT}

    @pytest.mark.parametrize(
        "variable, key",
        [
            ("QUEUE_POLICY_DLQ_MESSAGE_TTL_MS", "message-ttl"),
            ("QUEUE_POLICY_DLQ_MAX_LENGTH", "max-length"),
        ],
        ids=["message_ttl", "max_length"],
    )
    def test_carries_an_optional_bound_when_it_is_set(self, policy_env, variable, key):
        policy_env.setenv(variable, "5000")

        definition = apply_queue_policy.build_dead_letter_definition(10)

        assert definition == {"delivery-limit": DLQ_DELIVERY_LIMIT, key: 5000}

    def test_carries_both_optional_bounds_when_both_are_set(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_DLQ_MESSAGE_TTL_MS", "5000")
        policy_env.setenv("QUEUE_POLICY_DLQ_MAX_LENGTH", "7")

        definition = apply_queue_policy.build_dead_letter_definition(10)

        assert definition == {
            "delivery-limit": DLQ_DELIVERY_LIMIT,
            "message-ttl": 5000,
            "max-length": 7,
        }

    @pytest.mark.parametrize(
        "variable",
        ["QUEUE_POLICY_DLQ_MESSAGE_TTL_MS", "QUEUE_POLICY_DLQ_MAX_LENGTH"],
        ids=["message_ttl", "max_length"],
    )
    def test_a_blank_optional_bound_is_omitted(self, policy_env, variable):
        policy_env.setenv(variable, "  ")

        definition = apply_queue_policy.build_dead_letter_definition(10)

        assert definition == {"delivery-limit": DLQ_DELIVERY_LIMIT}

    @pytest.mark.parametrize("key", ["overflow", "expires"])
    def test_never_carries_the_event_queue_policys_other_keys(self, key):
        # `DEFAULT_ENV` sets QUEUE_POLICY_OVERFLOW and QUEUE_POLICY_EXPIRES_MS.
        # On a quorum queue a policy's overflow wins over the queue's own
        # drop-head, and the dead-letter queue must never be reaped when idle.
        assert key not in apply_queue_policy.build_dead_letter_definition(10)


class TestDeadLetterDeliveryLimitRefusal:
    """The chart's render guards on the dead-letter delivery limit, repeated
    here because anything can run the hook with its own environment."""

    @pytest.fixture(autouse=True)
    def _dead_letter_rows(self, dead_letter_env):
        pass

    def test_a_negative_limit_is_rejected(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_DLQ_DELIVERY_LIMIT", "-1")

        with pytest.raises(PolicyApplyError, match="must be >= 0"):
            apply_queue_policy.build_dead_letter_definition(10)

    def test_the_negative_refusal_names_the_repair_loop(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_DLQ_DELIVERY_LIMIT", "-1")

        with pytest.raises(PolicyApplyError, match="rabbitmq-server#14202"):
            apply_queue_policy.build_dead_letter_definition(10)

    def test_the_event_queue_limit_itself_is_rejected(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_DLQ_DELIVERY_LIMIT", "10")

        with pytest.raises(PolicyApplyError, match="must be greater than"):
            apply_queue_policy.build_dead_letter_definition(10)

    def test_a_limit_below_the_event_queue_limit_is_rejected(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_DLQ_DELIVERY_LIMIT", "5")

        with pytest.raises(PolicyApplyError, match="must be greater than"):
            apply_queue_policy.build_dead_letter_definition(10)

    def test_the_refusal_gives_the_inherited_count_reason(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_DLQ_DELIVERY_LIMIT", "10")

        with pytest.raises(PolicyApplyError, match="carries the failed-delivery"):
            apply_queue_policy.build_dead_letter_definition(10)

    def test_one_above_the_event_queue_limit_is_accepted(self, policy_env):
        # The boundary of the rule above.
        policy_env.setenv("QUEUE_POLICY_DLQ_DELIVERY_LIMIT", "11")

        definition = apply_queue_policy.build_dead_letter_definition(10)

        assert definition["delivery-limit"] == 11

    def test_the_limit_is_compared_with_the_event_queue_policys_own(
        self, broker, policy_env
    ):
        # apply_policy hands build_dead_letter_definition the event-queue
        # limit from the environment, not a constant.
        policy_env.setenv("QUEUE_POLICY_DELIVERY_LIMIT", "50")
        policy_env.setenv("QUEUE_POLICY_DLQ_DELIVERY_LIMIT", "50")
        broker()

        with pytest.raises(PolicyApplyError, match="must be greater than"):
            apply_queue_policy.apply_policy()

    def test_a_non_integer_limit_is_rejected(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_DLQ_DELIVERY_LIMIT", "1e9")

        with pytest.raises(PolicyApplyError, match="must be an integer"):
            apply_queue_policy.build_dead_letter_definition(10)

    def test_a_missing_limit_is_rejected(self, policy_env):
        policy_env.delenv("QUEUE_POLICY_DLQ_DELIVERY_LIMIT")

        with pytest.raises(
            PolicyApplyError, match="QUEUE_POLICY_DLQ_DELIVERY_LIMIT must be set"
        ):
            apply_queue_policy.build_dead_letter_definition(10)


class TestDeadLetterOptionalBoundRefusal:
    """A set optional bound must be an integer >= 1: 0 would remove every
    dead letter the moment it reaches the dead-letter queue."""

    @pytest.fixture(autouse=True)
    def _dead_letter_rows(self, dead_letter_env):
        pass

    @pytest.mark.parametrize(
        "variable",
        ["QUEUE_POLICY_DLQ_MESSAGE_TTL_MS", "QUEUE_POLICY_DLQ_MAX_LENGTH"],
        ids=["message_ttl", "max_length"],
    )
    @pytest.mark.parametrize("value", ["0", "-5"], ids=["zero", "negative"])
    def test_a_value_below_one_is_rejected(self, policy_env, variable, value):
        policy_env.setenv(variable, value)

        with pytest.raises(PolicyApplyError, match=f"{variable} is {value}"):
            apply_queue_policy.build_dead_letter_definition(10)

    @pytest.mark.parametrize(
        "variable",
        ["QUEUE_POLICY_DLQ_MESSAGE_TTL_MS", "QUEUE_POLICY_DLQ_MAX_LENGTH"],
        ids=["message_ttl", "max_length"],
    )
    def test_a_non_integer_value_is_rejected(self, policy_env, variable):
        policy_env.setenv(variable, "abc")

        with pytest.raises(PolicyApplyError, match="must be an integer"):
            apply_queue_policy.build_dead_letter_definition(10)

    def test_one_is_accepted(self, policy_env):
        policy_env.setenv("QUEUE_POLICY_DLQ_MAX_LENGTH", "1")

        definition = apply_queue_policy.build_dead_letter_definition(10)

        assert definition["max-length"] == 1


class TestDeadLetterPolicyName:
    """A present name must be non-blank and differ from the event-queue
    policy's: policies are keyed by name, so a shared name would make the
    dead-letter PUT overwrite the event-queue policy while the Job reports
    success. The blank and shared names are refused in
    ``TestDeadLetterRefusalsLandBeforeAnyRequest``; these are the cases that
    table does not cover."""

    @pytest.fixture(autouse=True)
    def _dead_letter_rows(self, dead_letter_env):
        pass

    def test_a_padded_event_queue_name_is_matched_too(self, broker, policy_env):
        policy_env.setenv("QUEUE_POLICY_NAME", f" {DLQ_POLICY_NAME}  ")
        broker()

        with pytest.raises(PolicyApplyError, match="must differ"):
            apply_queue_policy.apply_policy()

    def test_the_shared_name_refusal_is_logged_against_that_policy(
        self, broker, policy_env, caplog
    ):
        policy_env.setenv("QUEUE_POLICY_DLQ_NAME", POLICY_NAME)
        broker()

        with caplog.at_level(logging.ERROR, logger="apply_queue_policy"):
            apply_queue_policy.main()

        assert "Failed to apply the dead-letter-queue policy: " in caplog.text


class _Refusal(NamedTuple):
    """A refused dead-letter-queue value: the environment change that causes
    it, and a fragment its error message must carry."""

    env: dict[str, str]
    message: str


# Each dead-letter-queue refusal. A present but blank name is a broken render,
# not "off", so it is refused like the rest.
DEAD_LETTER_REFUSALS = [
    _Refusal({"QUEUE_POLICY_DLQ_DELIVERY_LIMIT": "-1"}, "must be >= 0"),
    _Refusal({"QUEUE_POLICY_DLQ_DELIVERY_LIMIT": "10"}, "must be greater than"),
    _Refusal({"QUEUE_POLICY_DLQ_DELIVERY_LIMIT": "abc"}, "must be an integer"),
    _Refusal(
        {"QUEUE_POLICY_DLQ_MESSAGE_TTL_MS": "0"}, "QUEUE_POLICY_DLQ_MESSAGE_TTL_MS"
    ),
    _Refusal({"QUEUE_POLICY_DLQ_MAX_LENGTH": "0"}, "QUEUE_POLICY_DLQ_MAX_LENGTH"),
    _Refusal({"QUEUE_POLICY_DLQ_NAME": ""}, "QUEUE_POLICY_DLQ_NAME"),
    _Refusal({"QUEUE_POLICY_DLQ_NAME": "  "}, "QUEUE_POLICY_DLQ_NAME"),
    _Refusal({"QUEUE_POLICY_DLQ_NAME": POLICY_NAME}, "must differ"),
    _Refusal({"QUEUE_POLICY_DLQ_NAME": f" {POLICY_NAME} "}, "must differ"),
    _Refusal({"QUEUE_POLICY_DLQ_PRIORITY": "high"}, "QUEUE_POLICY_DLQ_PRIORITY"),
    _Refusal({"QUEUE_POLICY_DLQ_PATTERN": ""}, "QUEUE_POLICY_DLQ_PATTERN"),
]
DEAD_LETTER_REFUSAL_IDS = [
    "negative_limit",
    "limit_equal_to_the_event_queue_limit",
    "non_integer_limit",
    "zero_message_ttl",
    "zero_max_length",
    "blank_name",
    "whitespace_name",
    "shared_name",
    "padded_shared_name",
    "non_integer_priority",
    "blank_pattern",
]


@pytest.mark.parametrize("refusal", DEAD_LETTER_REFUSALS, ids=DEAD_LETTER_REFUSAL_IDS)
class TestDeadLetterRefusalsLandBeforeAnyRequest:
    """A refused dead-letter value must not leave the event-queue policy
    applied and the dead-letter-queue policy not: every input is checked
    before the first HTTP call."""

    @pytest.fixture(autouse=True)
    def _refused(self, dead_letter_env, refusal):
        for name, value in refusal.env.items():
            dead_letter_env.setenv(name, value)

    def test_the_refusal_says_why(self, broker, refusal):
        broker()

        with pytest.raises(PolicyApplyError, match=refusal.message):
            apply_queue_policy.apply_policy()

    def test_no_request_reaches_the_broker(self, broker):
        fake = broker()

        with pytest.raises(PolicyApplyError):
            apply_queue_policy.apply_policy()

        assert fake.calls == []

    def test_the_failure_is_attributed_to_the_dead_letter_policy(self, broker):
        broker()

        with pytest.raises(PolicyApplyError) as excinfo:
            apply_queue_policy.apply_policy()

        assert excinfo.value.policy.startswith("the dead-letter-queue policy")

    def test_the_exit_code_is_non_zero(self, broker):
        broker()

        assert apply_queue_policy.main() == 1

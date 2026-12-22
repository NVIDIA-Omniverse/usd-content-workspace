# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The warn-only check for other policies that match the DLQ.

The claim pinned here:

- **Other policies that match the dead-letter queue are reported, and only
  reported.** RabbitMQ applies one regular policy per queue, so such a policy
  either loses to the chart's dead-letter-queue policy or displaces it, and
  nothing else says so. One WARNING per such policy, from the list already
  read, says which -- and it adds no call and changes no PUT or exit code.
"""

from __future__ import annotations

import pytest
import urllib3

from public_scripts import apply_queue_policy
from tests.public_scripts.apply_queue_policy.fake_broker import (
    DLQ_PATTERN,
    FakeResponse,
    VHOST,
    broker_dlq_policy,
    broker_policy,
    listed,
    warning_messages,
)


class TestLiteralQueueName:
    """The one queue name an anchored literal pattern matches, or None."""

    @pytest.mark.parametrize(
        "pattern, expected",
        [
            (DLQ_PATTERN, "events.dlq"),
            (r"^ev\-x$", "ev-x"),
            ("^plain-name$", "plain-name"),
            (r"^a\$b$", "a$b"),
        ],
        ids=["escaped_dot", "escaped_hyphen", "no_escapes", "escaped_dollar"],
    )
    def test_an_anchored_literal_names_its_queue(self, pattern, expected):
        assert apply_queue_policy.literal_queue_name(pattern) == expected

    @pytest.mark.parametrize(
        "pattern",
        [
            r"^events.dlq$",
            r"^events\d$",
            r"^events\1$",
            "^events\\$",
            "^$",
            r"events\.dlq",
            r"^events\.dlq",
            r"events\.dlq$",
            "^a|b$",
            "^a(b)$",
        ],
        ids=[
            "unescaped_metacharacter",
            "escaped_letter",
            "escaped_digit",
            "trailing_backslash",
            "empty",
            "unanchored",
            "no_end_anchor",
            "no_start_anchor",
            "alternation",
            "group",
        ],
    )
    def test_any_other_pattern_names_no_single_queue(self, pattern):
        assert apply_queue_policy.literal_queue_name(pattern) is None


# The name of an operator's policy that also matches the dead-letter queue.
COMPETITOR = "ops-catch-all"

# A chart dead-letter delivery limit that is not the default, so a WARNING
# that hard-coded the default would fail.
CONFIGURED_DLQ_DELIVERY_LIMIT = "4242"


def _competitor(
    name=COMPETITOR, pattern=".*", priority=0, apply_to="all", definition=None
) -> dict:
    """Another regular policy as the list GET returns it. ``apply_to=None``
    leaves the field out."""
    body = {
        "vhost": VHOST,
        "name": name,
        "pattern": pattern,
        "priority": priority,
        "definition": {"expires": 3600000} if definition is None else definition,
    }
    if apply_to is not None:
        body["apply-to"] = apply_to
    return body


def _only_warning(caplog) -> str:
    warnings = warning_messages(caplog)
    assert len(warnings) == 1, warnings
    return warnings[0]


class TestCompetingDeadLetterPolicies:
    """
    Only one regular policy applies to a queue, so another policy that
    matches the dead-letter queue either loses to the chart's
    dead-letter-queue policy (and its own bounds silently stop applying
    there) or displaces it (and, without ``delivery-limit``, puts the queue
    back on RabbitMQ's default of 20). The hook says which, in one WARNING
    per such policy, from the list it already read.
    """

    @pytest.fixture(autouse=True)
    def _dead_letter_rows(self, dead_letter_env):
        pass

    def _run(self, broker, *others, get=None):
        fake = broker(get=get or listed(broker_policy(), broker_dlq_policy(), *others))
        apply_queue_policy.apply_policy()
        return fake

    def test_an_outranked_policy_is_named_with_the_bounds_it_lowered(
        self, broker, module_logs
    ):
        self._run(
            broker,
            _competitor(definition={"message-ttl": 3600000, "max-length": 500}),
        )

        warning = _only_warning(module_logs)
        assert "message-ttl=3600000, max-length=500" in warning

    def test_an_outranked_policy_is_said_to_be_outranked(self, broker, module_logs):
        self._run(broker, _competitor(definition={"max-length": 500}))

        assert "outranks it, so none of its keys apply" in _only_warning(module_logs)

    def test_an_outranked_policy_without_bounds_lists_its_keys(
        self, broker, module_logs
    ):
        self._run(
            broker, _competitor(definition={"overflow": "reject-publish", "expires": 1})
        )

        assert "The keys that no longer apply there: expires, overflow" in (
            _only_warning(module_logs)
        )

    def test_an_outranking_policy_without_a_limit_gives_the_configured_limit(
        self, broker, module_logs, policy_env
    ):
        policy_env.setenv(
            "QUEUE_POLICY_DLQ_DELIVERY_LIMIT", CONFIGURED_DLQ_DELIVERY_LIMIT
        )
        self._run(broker, _competitor(priority=5))

        assert (
            f"(the chart's dead-letter-queue policy uses "
            f"{CONFIGURED_DLQ_DELIVERY_LIMIT})" in _only_warning(module_logs)
        )

    def test_an_outranking_policy_without_a_limit_names_the_default_of_20(
        self, broker, module_logs
    ):
        self._run(broker, _competitor(priority=5))

        assert "applies its default of 20" in _only_warning(module_logs)

    def test_an_outranking_policy_is_said_to_outrank(self, broker, module_logs):
        self._run(broker, _competitor(priority=5))

        assert "so the chart's policy does not apply" in _only_warning(module_logs)

    def test_an_outranking_policy_with_a_limit_names_that_limit(
        self, broker, module_logs
    ):
        self._run(broker, _competitor(priority=5, definition={"delivery-limit": 30}))

        assert "its delivery-limit (30) decides" in _only_warning(module_logs)

    def test_an_outranking_policy_with_a_limit_does_not_claim_the_default(
        self, broker, module_logs
    ):
        self._run(broker, _competitor(priority=5, definition={"delivery-limit": 30}))

        assert "default of 20" not in _only_warning(module_logs)

    def test_an_equal_priority_is_said_to_be_nondeterministic(
        self, broker, module_logs
    ):
        self._run(broker, _competitor(priority=1))

        assert "which one is not deterministic" in _only_warning(module_logs)

    def test_a_definition_that_is_not_an_object_counts_as_no_keys(
        self, broker, module_logs
    ):
        competitor = _competitor(priority=5)
        competitor["definition"] = "not-an-object"
        self._run(broker, competitor)

        assert "it sets no delivery-limit" in _only_warning(module_logs)

    def test_each_matching_policy_gets_its_own_warning(self, broker, module_logs):
        self._run(
            broker,
            _competitor(name="ops-a", priority=0),
            _competitor(name="ops-b", priority=5),
        )

        assert len(warning_messages(module_logs)) == 2

    def test_an_uncompilable_pattern_is_reported_as_not_evaluated(
        self, broker, module_logs
    ):
        self._run(broker, _competitor(pattern="(", priority=5))

        assert "Could not evaluate whether policy 'ops-catch-all'" in (
            _only_warning(module_logs)
        )

    @pytest.mark.parametrize("apply_to", ["all", "queues", "quorum_queues", None])
    def test_a_policy_that_reaches_quorum_queues_is_reported(
        self, broker, module_logs, apply_to
    ):
        self._run(broker, _competitor(apply_to=apply_to))

        assert len(warning_messages(module_logs)) == 1

    @pytest.mark.parametrize("apply_to", ["exchanges", "classic_queues", "streams"])
    def test_a_policy_that_cannot_reach_the_queue_is_not_reported(
        self, broker, module_logs, apply_to
    ):
        self._run(broker, _competitor(apply_to=apply_to))

        assert warning_messages(module_logs) == []

    @pytest.mark.parametrize(
        "pattern",
        [r"\.dlq$", "dlq", r"^events\."],
        ids=["suffix", "substring", "prefix"],
    )
    def test_a_pattern_matching_part_of_the_name_is_reported(
        self, broker, module_logs, pattern
    ):
        # RabbitMQ matches a policy pattern anywhere in the name, and
        # `\.dlq$` is the usual way to aim a policy at a dead-letter queue.
        self._run(broker, _competitor(pattern=pattern, priority=5))

        assert len(warning_messages(module_logs)) == 1

    def test_a_policy_whose_pattern_misses_the_queue_is_not_reported(
        self, broker, module_logs
    ):
        self._run(broker, _competitor(pattern="^event-queue:", priority=5))

        assert warning_messages(module_logs) == []

    def test_the_charts_own_policies_are_not_reported(self, broker, module_logs):
        # Both would match and outrank, but they are the chart's own, matched
        # by name -- even when the broker's copy is stale.
        self._run(
            broker,
            get=listed(
                broker_policy(pattern=".*", priority=5),
                broker_dlq_policy(priority=0),
            ),
        )

        assert warning_messages(module_logs) == []

    @pytest.mark.parametrize(
        "field, value",
        [("pattern", 7), ("priority", "high")],
        ids=["non_string_pattern", "non_integer_priority"],
    )
    def test_a_malformed_entry_is_skipped(self, broker, module_logs, field, value):
        competitor = _competitor(priority=5)
        competitor[field] = value
        self._run(broker, competitor)

        assert warning_messages(module_logs) == []

    def test_a_pattern_naming_no_single_queue_skips_the_check(
        self, broker, module_logs, policy_env
    ):
        policy_env.setenv("QUEUE_POLICY_DLQ_PATTERN", r"^events\.dlq.*$")
        self._run(broker, _competitor(priority=5))

        assert warning_messages(module_logs) == []

    def test_a_pattern_naming_no_single_queue_is_logged_at_info(
        self, broker, module_logs, policy_env
    ):
        policy_env.setenv("QUEUE_POLICY_DLQ_PATTERN", r"^events\.dlq.*$")
        self._run(broker, _competitor(priority=5))

        assert "does not name a single queue" in module_logs.text


class TestCompetingPoliciesChangeNothingApplied:
    """The overlap check is warn-only: no call, PUT decision or exit code
    changes because another policy matches the dead-letter queue."""

    # Every way another policy can relate to the chart's (priority 1).
    COMPETITORS = [
        _competitor(priority=0),
        _competitor(priority=1),
        _competitor(priority=5),
        _competitor(pattern="(", priority=5),
    ]
    COMPETITOR_IDS = ["outranked", "equal", "outranking", "uncompilable"]

    @pytest.fixture(autouse=True)
    def _dead_letter_rows(self, dead_letter_env):
        pass

    @pytest.mark.parametrize("competitor", COMPETITORS, ids=COMPETITOR_IDS)
    def test_both_current_still_issues_no_put(self, broker, competitor):
        fake = broker(get=listed(broker_policy(), broker_dlq_policy(), competitor))

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET"]

    @pytest.mark.parametrize("competitor", COMPETITORS, ids=COMPETITOR_IDS)
    def test_both_missing_still_makes_the_budgeted_calls(self, broker, competitor):
        fake = broker(get=listed(competitor))

        apply_queue_policy.apply_policy()

        assert fake.methods == ["GET", "PUT", "PUT"]

    @pytest.mark.parametrize("competitor", COMPETITORS, ids=COMPETITOR_IDS)
    def test_the_exit_code_is_still_zero(self, broker, competitor):
        broker(get=listed(competitor))

        assert apply_queue_policy.main() == 0


class TestNoOverlapCheckWithoutTheDeadLetterPolicy:
    def test_no_warning_when_the_dead_letter_policy_is_not_configured(
        self, broker, module_logs
    ):
        broker(get=listed(broker_policy(), _competitor(priority=5)))

        apply_queue_policy.apply_policy()

        assert warning_messages(module_logs) == []


class TestNoOverlapCheckAfterAFailedRead:
    """With nothing read there is nothing to compare, so the read failure's
    own handling is all that is logged."""

    @pytest.fixture(autouse=True)
    def _dead_letter_rows(self, dead_letter_env):
        pass

    @pytest.mark.parametrize(
        "get",
        [FakeResponse(404), FakeResponse(200, b"not json")],
        ids=["unknown_vhost", "unparseable_body"],
    )
    def test_no_warning(self, broker, module_logs, get):
        broker(get=get)

        apply_queue_policy.apply_policy()

        assert warning_messages(module_logs) == []

    def test_a_read_that_never_connects_logs_no_overlap_warning(
        self, broker, module_logs
    ):
        # The retries and the read failure log their own WARNINGs; none of
        # them is about the dead-letter queue.
        broker(get=urllib3.exceptions.HTTPError("no route"))

        apply_queue_policy.apply_policy()

        assert [
            w for w in warning_messages(module_logs) if "dead-letter queue" in w
        ] == []

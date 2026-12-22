# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The dead-letter-queue policy's rows, pattern and guards.

The last of the five claims that carry real risk for the queue policy hook Job
is pinned here (claims 1-3 are in ``test_policy_values.py``, claim 4 in
``test_job_pod.py``):

5. **The dead-letter-queue policy reaches the dead-letter queue, and only
   with a delivery limit that keeps returns from deleting dead letters.** The
   DLQ is a quorum queue with no delivery limit of its own and no dead-letter
   exchange, so with no policy RabbitMQ 4.x applies its default of 20 and
   deletes a dead letter, without notice, once its returns reach it. Its match
   pattern is hardcoded like the event-queue one, so it is pinned to the
   default of the service's ``dead_letter_queue_name`` setting, read from the
   settings model rather than re-quoted. Its guards refuse every value that
   would bring the loss back (null, non-numeric, negative, or no higher than
   the event-queue limit), and no value can put ``overflow`` into it, since a
   policy's overflow would replace the queue's own ``drop-head``.
"""

import re

import pytest

from app.config.settings import Settings
from app.lib.queue_names import QUEUE_NAME_PREFIX
from public_scripts import apply_queue_policy, queue_policy_inputs
from tests.helm.queue_policy_hook_template.hook_render import (
    DEFINITION,
    DLQ,
    DLQ_DEFINITION,
    DLQ_OPTIONAL_SET,
    HOOK_JOB_TEMPLATE,
    REPORTED_KIND,
    REQUIRED_SET,
    TYPE_GUARD_FRAGMENT,
    documents,
    env_names,
    helm_template,
    literal_env,
    needs_helm,
    render,
    render_error,
)

pytestmark = needs_helm

DLQ_DISABLED = f"{DLQ}.enabled=false"

# Every dead-letter-queue variable the hook reads, from the constants of the
# module that defines them, so a row the module gains is checked here without
# being re-listed, and without depending on the entry module re-exporting it.
DLQ_ENV_NAMES = {
    value
    for name, value in vars(queue_policy_inputs).items()
    if name.startswith("ENV_DLQ_")
}

# The two rows a stock render omits, because their values default to null.
DLQ_OPTIONAL_ENV_NAMES = {
    "QUEUE_POLICY_DLQ_MESSAGE_TTL_MS",
    "QUEUE_POLICY_DLQ_MAX_LENGTH",
}

# The event-queue rows a render with the dead-letter-queue policy disabled must
# keep: the ones that carry its scope and its bounds.
EVENT_QUEUE_ENV_NAMES = {
    "QUEUE_POLICY_NAME",
    "QUEUE_POLICY_PATTERN",
    "QUEUE_POLICY_PRIORITY",
    "QUEUE_POLICY_APPLY_TO",
    "QUEUE_POLICY_DELIVERY_LIMIT",
    "QUEUE_POLICY_MESSAGE_TTL_MS",
    "QUEUE_POLICY_MAX_LENGTH",
    "QUEUE_POLICY_OVERFLOW",
    "QUEUE_POLICY_EXPIRES_MS",
}

# The dead-letter queue's name as the service declares it on a chart
# deployment: the setting's default, which the chart does not let anyone change.
DEFAULT_DEAD_LETTER_QUEUE_NAME = Settings.model_fields["dead_letter_queue_name"].default

# Every refused dead-letter-queue value, and the values path its message must
# name. (label, --set overrides, --set-string overrides, values path)
DLQ_REFUSALS = [
    (
        "deliveryLimit_null",
        (f"{DLQ_DEFINITION}.deliveryLimit=null",),
        (),
        f"{DLQ_DEFINITION}.deliveryLimit",
    ),
    (
        "deliveryLimit_string",
        (f"{DLQ_DEFINITION}.deliveryLimit=abc",),
        (),
        f"{DLQ_DEFINITION}.deliveryLimit",
    ),
    (
        "deliveryLimit_negative",
        (f"{DLQ_DEFINITION}.deliveryLimit=-1",),
        (),
        f"{DLQ_DEFINITION}.deliveryLimit",
    ),
    (
        "deliveryLimit_equal_to_the_event_queue_limit",
        (f"{DLQ_DEFINITION}.deliveryLimit=10",),
        (),
        f"{DLQ_DEFINITION}.deliveryLimit",
    ),
    (
        "deliveryLimit_equal_to_a_raised_event_queue_limit",
        (
            f"{DEFINITION}.deliveryLimit=50",
            f"{DLQ_DEFINITION}.deliveryLimit=50",
        ),
        (),
        f"{DLQ_DEFINITION}.deliveryLimit",
    ),
    (
        "messageTtlMs_zero",
        (f"{DLQ_DEFINITION}.messageTtlMs=0",),
        (),
        f"{DLQ_DEFINITION}.messageTtlMs",
    ),
    (
        "messageTtlMs_string",
        (f"{DLQ_DEFINITION}.messageTtlMs=abc",),
        (),
        f"{DLQ_DEFINITION}.messageTtlMs",
    ),
    (
        "maxLength_zero",
        (f"{DLQ_DEFINITION}.maxLength=0",),
        (),
        f"{DLQ_DEFINITION}.maxLength",
    ),
    (
        "maxLength_string",
        (f"{DLQ_DEFINITION}.maxLength=abc",),
        (),
        f"{DLQ_DEFINITION}.maxLength",
    ),
    ("name_empty", (f"{DLQ}.name=",), (), f"{DLQ}.name"),
    ("name_null", (f"{DLQ}.name=null",), (), f"{DLQ}.name"),
    (
        "name_shared_with_the_event_queue_policy",
        (f"{DLQ}.name=event-queue-limits",),
        (),
        f"{DLQ}.name",
    ),
    (
        "name_shared_with_a_renamed_event_queue_policy",
        ("policyHook.policy.name=shared-limits", f"{DLQ}.name=shared-limits"),
        (),
        f"{DLQ}.name",
    ),
    ("priority_null", (f"{DLQ}.priority=null",), (), f"{DLQ}.priority"),
    ("priority_string", (), (f"{DLQ}.priority=abc",), f"{DLQ}.priority"),
]
DLQ_REFUSAL_IDS = [label for label, _, _, _ in DLQ_REFUSALS]


class TestDeadLetterPolicyRows:
    """The stock render carries the dead-letter-queue policy."""

    def test_the_name_renders(self, hook_env):
        assert hook_env["QUEUE_POLICY_DLQ_NAME"] == "dead-letter-queue-limits"

    def test_the_priority_renders(self, hook_env):
        assert hook_env["QUEUE_POLICY_DLQ_PRIORITY"] == "1"

    def test_the_delivery_limit_renders(self, hook_env):
        assert hook_env["QUEUE_POLICY_DLQ_DELIVERY_LIMIT"] == "1000000000"

    def test_the_optional_bounds_are_omitted_by_default(self, hook_env):
        assert DLQ_OPTIONAL_ENV_NAMES.isdisjoint(hook_env)

    @pytest.mark.parametrize("key", ["messageTtlMs", "maxLength"])
    def test_an_explicit_null_bound_is_omitted(self, key):
        names = env_names(f"{DLQ_DEFINITION}.{key}=null")

        assert DLQ_OPTIONAL_ENV_NAMES.isdisjoint(names)

    def test_every_variable_the_module_reads_can_render(self, dlq_env_with_every_row):
        assert DLQ_ENV_NAMES <= set(dlq_env_with_every_row)

    def test_the_module_has_dead_letter_variables_to_check(self):
        # Keeps the test above from passing on an empty set.
        assert {"QUEUE_POLICY_DLQ_NAME", "QUEUE_POLICY_DLQ_PATTERN"} <= DLQ_ENV_NAMES

    @pytest.mark.parametrize(
        "key, env_name, expected",
        [
            ("messageTtlMs", "QUEUE_POLICY_DLQ_MESSAGE_TTL_MS", "1"),
            ("maxLength", "QUEUE_POLICY_DLQ_MAX_LENGTH", "1"),
        ],
        ids=["messageTtlMs", "maxLength"],
    )
    def test_the_lowest_legal_bound_renders(self, key, env_name, expected):
        env = literal_env(f"{DLQ_DEFINITION}.{key}={expected}")

        assert env[env_name] == expected


class TestDeadLetterPolicyPattern:
    """The pattern is the default of the service's `dead_letter_queue_name`.

    It is hardcoded in the template, not a value, because the chart does not
    expose that setting and has no extra-env passthrough, so a chart
    deployment always declares its dead-letter queue under the default name.
    Reading the default off the settings model is what makes this a drift
    guard: renaming the queue in the service fails here, rather than leaving
    the dead-letter queue on RabbitMQ's default limit of 20.
    """

    def test_the_pattern_is_anchored_to_the_settings_default(self, hook_env):
        expected = "^" + re.escape(DEFAULT_DEAD_LETTER_QUEUE_NAME) + "$"

        assert hook_env["QUEUE_POLICY_DLQ_PATTERN"] == expected

    def test_the_pattern_matches_the_dead_letter_queue(self, hook_env):
        pattern = hook_env["QUEUE_POLICY_DLQ_PATTERN"]

        assert re.search(pattern, DEFAULT_DEAD_LETTER_QUEUE_NAME)

    @pytest.mark.parametrize(
        "name",
        [
            DEFAULT_DEAD_LETTER_QUEUE_NAME.replace(".", "x"),
            f"{DEFAULT_DEAD_LETTER_QUEUE_NAME}-old",
            f"old-{DEFAULT_DEAD_LETTER_QUEUE_NAME}",
        ],
        ids=["unescaped_dot", "suffixed", "prefixed"],
    )
    def test_the_pattern_matches_no_other_queue(self, hook_env, name):
        # RabbitMQ matches a policy pattern with a regex search, so only the
        # anchors and the escaped dot keep it off every other queue.
        assert not re.search(hook_env["QUEUE_POLICY_DLQ_PATTERN"], name)

    def test_the_pattern_matches_no_event_queue(self, hook_env):
        name = f"{QUEUE_NAME_PREFIX}:some-queue"

        assert not re.search(hook_env["QUEUE_POLICY_DLQ_PATTERN"], name)

    @pytest.mark.parametrize(
        "override",
        [f"{DLQ}.pattern=.*", f"{DLQ_DEFINITION}.pattern=.*"],
        ids=["policy_level", "definition_level"],
    )
    def test_the_pattern_is_not_reachable_as_a_value(self, override, hook_env):
        env = literal_env(override)

        assert env["QUEUE_POLICY_DLQ_PATTERN"] == hook_env["QUEUE_POLICY_DLQ_PATTERN"]


class TestDeadLetterPolicyApplyTo:
    """The dead-letter-queue policy takes the event-queue policy's apply-to,
    `quorum_queues`, and no value can change it."""

    def test_there_is_no_apply_to_row_of_its_own(self, dlq_env_with_every_row):
        assert not any(
            "APPLY_TO" in name and "DLQ" in name for name in dlq_env_with_every_row
        )

    def test_the_shared_apply_to_is_quorum_queues(self, hook_env):
        assert hook_env["QUEUE_POLICY_APPLY_TO"] == "quorum_queues"

    @pytest.mark.parametrize(
        "override",
        [f"{DLQ}.applyTo=queues", f"{DLQ_DEFINITION}.applyTo=queues"],
        ids=["policy_level", "definition_level"],
    )
    def test_the_scope_is_not_reachable_as_a_value(self, override):
        env = literal_env(override)

        assert env["QUEUE_POLICY_APPLY_TO"] == "quorum_queues"


# The values paths an operator could plausibly try for an overflow on the
# dead-letter queue, plus the event-queue policy's own overflow, which is legal
# there and must stay there.
OVERFLOW_PATHS = [
    f"{DLQ_DEFINITION}.overflow=reject-publish",
    f"{DLQ}.overflow=reject-publish",
    f"{DEFINITION}.overflow=reject-publish",
]
OVERFLOW_PATH_IDS = ["dead_letter_definition", "dead_letter_policy", "event_queue"]


class TestNoOverflowOnTheDeadLetterPolicy:
    """No values path puts `overflow` into the dead-letter-queue policy.

    On a quorum queue a policy's overflow wins over the queue's own argument,
    so any overflow here would replace the dead-letter queue's `drop-head`.
    The check runs the render's own env through the apply module, which is
    what decides what the policy carries.
    """

    @pytest.mark.parametrize("override", OVERFLOW_PATHS, ids=OVERFLOW_PATH_IDS)
    def test_the_rendered_dead_letter_definition_has_no_overflow(
        self, override, monkeypatch
    ):
        env = literal_env(*DLQ_OPTIONAL_SET, override)
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        definition = apply_queue_policy.build_dead_letter_definition(
            int(env["QUEUE_POLICY_DELIVERY_LIMIT"])
        )

        assert "overflow" not in definition

    @pytest.mark.parametrize("override", OVERFLOW_PATHS, ids=OVERFLOW_PATH_IDS)
    def test_no_dead_letter_row_carries_an_overflow(self, override):
        names = env_names(override)

        assert not any("DLQ" in name and "OVERFLOW" in name for name in names)


class TestDeadLetterPolicyDisabled:
    """`deadLetterPolicy.enabled: false` drops the policy and nothing else."""

    def test_every_dead_letter_row_is_omitted(self):
        names = env_names(DLQ_DISABLED, *DLQ_OPTIONAL_SET)

        assert DLQ_ENV_NAMES.isdisjoint(names)

    def test_the_event_queue_rows_are_kept(self):
        names = env_names(DLQ_DISABLED)

        assert EVENT_QUEUE_ENV_NAMES <= names

    def test_the_event_queue_values_are_unchanged(self, hook_env):
        env = literal_env(DLQ_DISABLED)

        assert {name: env[name] for name in EVENT_QUEUE_ENV_NAMES} == {
            name: hook_env[name] for name in EVENT_QUEUE_ENV_NAMES
        }

    def test_disabling_the_hook_renders_no_job_with_the_policy_enabled(self):
        rendered = render(
            "policyHook.enabled=false",
            f"{DLQ}.enabled=true",
            show_only=HOOK_JOB_TEMPLATE,
        )

        assert documents(rendered) == []


class TestDeadLetterPolicyGuards:
    """Each refused dead-letter value fails the render and names its knob.

    The delivery limit is what keeps a returned dead letter from being
    deleted, so every value that would bring the loss back is refused: null and
    non-numeric (Helm coerces both to 0, which deletes every dead letter on
    its first return), negative (the #14202 policy-repair loop), and no higher
    than the event-queue limit (from RabbitMQ 4.3 a dead letter carries its
    origin's failed-delivery count into the DLQ). A shared name would make the
    dead-letter PUT overwrite the event-queue policy, and a null or non-numeric
    priority coerces to 0 and reopens the tie with a priority-0 policy.
    """

    @pytest.mark.parametrize(
        "label, overrides, string_overrides, knob", DLQ_REFUSALS, ids=DLQ_REFUSAL_IDS
    )
    def test_the_render_fails_and_names_the_knob(
        self, label, overrides, string_overrides, knob
    ):
        stderr = render_error(*REQUIRED_SET, *overrides, set_string=string_overrides)

        assert knob in stderr

    @pytest.mark.parametrize(
        "label, overrides, string_overrides, knob", DLQ_REFUSALS, ids=DLQ_REFUSAL_IDS
    )
    def test_disabling_the_policy_bypasses_the_guard(
        self, label, overrides, string_overrides, knob
    ):
        result = helm_template(
            *REQUIRED_SET, DLQ_DISABLED, *overrides, set_string=string_overrides
        )

        assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize(
        "label, overrides, string_overrides, knob", DLQ_REFUSALS, ids=DLQ_REFUSAL_IDS
    )
    def test_disabling_the_hook_bypasses_the_guard(
        self, label, overrides, string_overrides, knob
    ):
        result = helm_template(
            "policyHook.enabled=false", *overrides, set_string=string_overrides
        )

        assert result.returncode == 0, result.stderr

    def test_one_above_the_event_queue_limit_renders(self):
        # The boundary of the "greater than" rule.
        env = literal_env(f"{DLQ_DEFINITION}.deliveryLimit=11")

        assert env["QUEUE_POLICY_DLQ_DELIVERY_LIMIT"] == "11"

    def test_one_above_a_raised_event_queue_limit_renders(self):
        # The rule compares with the event-queue value, not a constant.
        env = literal_env(
            f"{DEFINITION}.deliveryLimit=50", f"{DLQ_DEFINITION}.deliveryLimit=51"
        )

        assert env["QUEUE_POLICY_DLQ_DELIVERY_LIMIT"] == "51"

    def test_the_negative_guard_names_the_repair_loop(self):
        stderr = render_error(*REQUIRED_SET, f"{DLQ_DEFINITION}.deliveryLimit=-1")

        assert "rabbitmq-server#14202" in stderr

    def test_the_ordering_guard_gives_the_inherited_count_reason(self):
        stderr = render_error(*REQUIRED_SET, f"{DLQ_DEFINITION}.deliveryLimit=10")

        assert "carries the failed-delivery count" in stderr

    def test_the_ordering_guard_names_the_event_queue_limit(self):
        stderr = render_error(*REQUIRED_SET, f"{DLQ_DEFINITION}.deliveryLimit=10")

        assert f"{DEFINITION}.deliveryLimit" in stderr

    @pytest.mark.parametrize(
        "override",
        [f"{DLQ_DEFINITION}.deliveryLimit=null", f"{DLQ}.priority=null"],
        ids=["deliveryLimit", "priority"],
    )
    def test_a_null_explains_the_zero_coercion(self, override):
        stderr = render_error(*REQUIRED_SET, override)

        assert "coerces nil" in stderr

    @pytest.mark.parametrize(
        "override",
        [f"{DLQ_DEFINITION}.deliveryLimit=null", f"{DLQ}.priority=null"],
        ids=["deliveryLimit", "priority"],
    )
    def test_a_null_keeps_its_own_message(self, override):
        # The null check must run before the shared type check, or a null is
        # answered with "must be a number, but got <nil>".
        stderr = render_error(*REQUIRED_SET, override)

        assert TYPE_GUARD_FRAGMENT not in stderr

    def test_a_non_numeric_priority_reports_the_kind_that_arrived(self):
        stderr = render_error(*REQUIRED_SET, set_string=(f"{DLQ}.priority=abc",))

        assert REPORTED_KIND in stderr

    def test_the_shared_name_guard_says_what_would_be_overwritten(self):
        stderr = render_error(*REQUIRED_SET, f"{DLQ}.name=event-queue-limits")

        assert "would overwrite the event-queue policy" in stderr

    def test_the_type_guard_names_the_dead_letter_consequence(self):
        # The shared type guard lists what a coerced 0 means for each bound;
        # without the dead-letter entry the operator is told only about the
        # event queues.
        stderr = render_error(*REQUIRED_SET, f"{DLQ_DEFINITION}.deliveryLimit=abc")

        assert "deletes every dead letter on its first return" in stderr

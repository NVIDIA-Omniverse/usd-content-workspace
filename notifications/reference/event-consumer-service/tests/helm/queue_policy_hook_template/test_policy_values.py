# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Chart-side pins for the queue policy hook Job (issues b.9dd and b.csc).

The Job in ``templates/queue-policy-hook-job.yaml`` applies a broker policy that
bounds the durable event queues and auto-reaps abandoned ones, and a second
policy that gives the dead-letter queue a delivery limit of its own (see claim
5, in ``test_dead_letter_policy.py``). Everything it does is decided at RENDER
time, so the render is where the invariants can be pinned; the Job itself only
forwards what the chart handed it.

This module pins the event-queue policy's pattern, scope and values, as
rendered. Five claims carry real risk and are the reason this package exists;
the first three are pinned here, claim 4 in ``test_job_pod.py`` and claim 5 in
``test_dead_letter_policy.py``:

1. **The match pattern is derived from the app's queue-naming contract.** The
   template hardcodes ``^event-queue:`` because it is not an operator knob, so
   nothing in the chart notices if ``QUEUE_NAME_PREFIX`` is renamed in
   ``app/lib/queue_names.py`` (where it is defined; ``rabbitmq_base`` only
   re-exports it) -- every event queue would silently go un-bounded. The
   pattern test IMPORTS that constant rather than quoting the literal a second
   time, which is what makes it a drift guard rather than a tautology.
2. **``apply-to: quorum_queues`` is the only thing keeping the policy off the
   non-durable queues.** Durable and non-durable queues share the
   ``event-queue:`` name prefix, so the pattern cannot separate them; only the
   durable declaration branch sets ``x-queue-type: quorum``. Widening the scope
   to ``queues`` would start drop-head-ing a live consumer's backlog on queues
   that have no dead-letter exchange to catch it, so the rendered scope is
   pinned here and the pattern is shown NOT to exclude a non-durable name on its
   own. There is deliberately no ``applyTo`` VALUE -- the template hardcodes
   ``quorum_queues``, which is why the pin is on the render rather than on a
   default, and why widening it takes a template edit that this test blocks by
   failing. (The other
   half of the separation -- which declaration carries ``x-queue-type: quorum``
   -- belongs to the app and is pinned in
   ``tests/app/lib/rabbitmq/rabbitmq_base/test_create_queue.py::TestCreateQueue``.)
3. **Numbers must render as integers.** Helm parses YAML ints as float64, so a
   bare ``| quote`` turns 86400000 into ``"8.64e+07"`` -- a value the broker
   rejects. The template runs every numeric knob through ``| int64 | quote``;
   the integer forms are pinned here so a dropped ``int64`` is caught by a test
   and not by a failed release.
"""

import re

import pytest

from app.lib.queue_names import QUEUE_NAME_PREFIX
from app.lib.rabbitmq.non_durable_queue_consumer import NonDurableQueueConsumer
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase

from tests.helm.queue_policy_hook_template.hook_render import (
    ESCAPE_HATCH,
    HOOK_JOB_TEMPLATE,
    REQUIRED_SET,
    documents,
    env_names,
    helm_template,
    hook_job,
    literal_env,
    needs_helm,
    render,
    render_error,
)

pytestmark = needs_helm

QUEUE_POLICY_COMPONENT = "queue-policy"


class TestPolicyPattern:
    """The pattern must track the app's queue-naming contract, not a literal.

    `QUEUE_NAME_PREFIX` is imported from its home in `app/lib/queue_names.py`
    so that renaming it in the app breaks this test; re-quoting
    `"^event-queue:"` here would assert nothing.
    """

    def test_pattern_is_derived_from_the_queue_name_prefix(self, hook_env):
        assert hook_env["QUEUE_POLICY_PATTERN"] == f"^{QUEUE_NAME_PREFIX}:"

    @pytest.mark.asyncio
    async def test_pattern_matches_a_durable_queue_name(self, hook_env, mock_queue_id):
        name = await RabbitMQBase._queue_name(mock_queue_id)

        assert re.match(hook_env["QUEUE_POLICY_PATTERN"], name)


class TestApplyToScope:
    """`apply-to: quorum_queues` is load-bearing scoping, not a tuning knob.

    The name pattern deliberately cannot separate durable from non-durable
    queues, so the queue TYPE is the whole separation. This class owns the
    chart's half of that: the rendered scope, and the fact that the pattern
    alone does NOT exclude a non-durable queue name. The app's half -- durable
    declarations carrying `x-queue-type: quorum` and non-durable ones carrying
    `x-queue-type: classic` -- is pinned by
    `tests/app/lib/rabbitmq/test_stream_queue_shape.py`, and by `TestCreateQueue`
    in `tests/app/lib/rabbitmq/rabbitmq_base/test_create_queue.py`
    (`test_declares_broker_durable_with_the_class_arguments`), which asserts
    the whole `declare_queue` call rather than one argument.
    """

    def test_apply_to_is_quorum_queues(self, hook_env):
        assert hook_env["QUEUE_POLICY_APPLY_TO"] == "quorum_queues"

    def test_the_scope_is_not_reachable_as_a_value(self):
        # There is no `policyHook.policy.applyTo`; the template hardcodes the
        # scope. Helm accepts a `--set` at an unknown path silently, so an
        # operator who believes it is a knob gets no error -- the render simply
        # has to ignore him. This also fails if the value plumbing is ever
        # restored, which is the change that would make widening possible again.
        env = literal_env("policyHook.policy.applyTo=queues")

        assert env["QUEUE_POLICY_APPLY_TO"] == "quorum_queues"

    @pytest.mark.asyncio
    async def test_pattern_alone_does_not_exclude_non_durable_queues(
        self, hook_env, mock_queue_id
    ):
        name = await NonDurableQueueConsumer._queue_name(mock_queue_id)

        assert re.match(hook_env["QUEUE_POLICY_PATTERN"], name)


class TestHookDisabled:
    """`policyHook.enabled=false` is the escape hatch: it must render nothing."""

    def test_no_job_document_is_rendered(self):
        rendered = render("policyHook.enabled=false", show_only=HOOK_JOB_TEMPLATE)

        assert documents(rendered) == []

    def test_no_queue_policy_job_appears_in_the_full_release(self):
        docs = documents(render("policyHook.enabled=false"))
        components = {
            doc.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/component")
            for doc in docs
        }

        assert QUEUE_POLICY_COMPONENT not in components

    def test_required_values_are_not_demanded_when_disabled(self):
        # The whole point of the hatch: a disabled hook must not make the
        # broker coordinates mandatory.
        result = helm_template("policyHook.enabled=false")

        assert result.returncode == 0, result.stderr


# (label, --set overrides that leave one required value empty, message fragment)
MISSING_REQUIRED_VALUES = [
    (
        "baseUrl",
        ("policyHook.managementApi.baseUrl=",),
        "policyHook.managementApi.baseUrl",
    ),
    (
        "existingSecret.name",
        ("policyHook.managementApi.existingSecret.name=",),
        "policyHook.managementApi.existingSecret.name",
    ),
]
MISSING_REQUIRED_IDS = [label for label, _, _ in MISSING_REQUIRED_VALUES]


class TestRequiredValueGuards:
    """An incompletely configured hook fails the render, never installs a no-op.

    A hook that silently does nothing is exactly the failure this feature
    exists to remove, so "refuses to render" is the contract.
    """

    @pytest.mark.parametrize(
        "label, overrides, fragment",
        MISSING_REQUIRED_VALUES,
        ids=MISSING_REQUIRED_IDS,
    )
    def test_render_fails_when_a_required_value_is_empty(
        self, label, overrides, fragment
    ):
        stderr = render_error(*REQUIRED_SET, *overrides)

        assert fragment in stderr

    @pytest.mark.parametrize(
        "label, overrides, fragment",
        MISSING_REQUIRED_VALUES,
        ids=MISSING_REQUIRED_IDS,
    )
    def test_guard_names_the_escape_hatch(self, label, overrides, fragment):
        stderr = render_error(*REQUIRED_SET, *overrides)

        assert ESCAPE_HATCH in stderr

    def test_bare_default_render_fails_without_broker_coordinates(self):
        # The shipped default is `enabled: true` with empty coordinates, so a
        # bare render must fail -- this is why every other tests/helm module
        # passes `policyHook.enabled=false`.
        result = helm_template()

        assert result.returncode != 0


VHOST_VALUE = "policyHook.managementApi.vhost"


class TestOptionalVhost:
    """`managementApi.vhost` is optional; leaving it empty omits the env row.

    The chart cannot read the service's AMQP URI at render time (it lives in a
    Secret), so an empty vhost is not a render failure. For a value of `""` or
    null the chart omits the `QUEUE_POLICY_VHOST` row, and omitting it is how
    the chart says "unset". The Job does not depend on the row being absent: it
    treats a blank or whitespace-only value as unset too and takes the vhost
    from the URI either way (pinned in
    `tests/public_scripts/apply_queue_policy/test_target.py::TestResolveVhost`). A set
    value pins the vhost and has to reach the Job verbatim.
    """

    def test_stock_render_succeeds_without_a_vhost(self):
        result = helm_template(*REQUIRED_SET, show_only=HOOK_JOB_TEMPLATE)

        assert result.returncode == 0, result.stderr

    def test_stock_render_omits_the_vhost_row(self):
        assert "QUEUE_POLICY_VHOST" not in env_names()

    def test_an_empty_vhost_omits_the_row(self):
        assert "QUEUE_POLICY_VHOST" not in env_names(f"{VHOST_VALUE}=")

    def test_a_null_vhost_omits_the_row(self):
        # `--set ...=null` is the other way an operator says "unset".
        assert "QUEUE_POLICY_VHOST" not in env_names(f"{VHOST_VALUE}=null")

    def test_a_set_vhost_is_rendered_verbatim(self):
        env = literal_env(f"{VHOST_VALUE}=notifications")

        assert env["QUEUE_POLICY_VHOST"] == "notifications"

    def test_the_default_vhost_is_rendered_as_a_bare_slash(self):
        # `/` is a real, pinnable vhost name and must not be treated as empty.
        env = literal_env(f"{VHOST_VALUE}=/")

        assert env["QUEUE_POLICY_VHOST"] == "/"


# Every numeric knob that reaches the Job as a string. Helm parses YAML ints as
# float64, so a `| quote` without `| int64` renders "8.64e+07" and the broker
# rejects the policy.
NUMERIC_ENV_DEFAULTS = [
    ("QUEUE_POLICY_PRIORITY", "0"),
    ("QUEUE_POLICY_DELIVERY_LIMIT", "10"),
    ("QUEUE_POLICY_MESSAGE_TTL_MS", "86400000"),
    ("QUEUE_POLICY_MAX_LENGTH", "100000"),
    ("QUEUE_POLICY_EXPIRES_MS", "86400000"),
    ("QUEUE_POLICY_DLQ_PRIORITY", "1"),
    ("QUEUE_POLICY_DLQ_DELIVERY_LIMIT", "1000000000"),
]


class TestNumericValuesRenderAsIntegers:
    """No scientific notation, on the defaults or on an overridden value."""

    @pytest.mark.parametrize(
        "name, expected", NUMERIC_ENV_DEFAULTS, ids=[n for n, _ in NUMERIC_ENV_DEFAULTS]
    )
    def test_default_renders_as_an_integer_string(self, hook_env, name, expected):
        assert hook_env[name] == expected

    def test_an_overridden_large_value_renders_as_an_integer_string(self):
        env = literal_env("policyHook.policy.definition.messageTtlMs=604800000")

        assert env["QUEUE_POLICY_MESSAGE_TTL_MS"] == "604800000"

    @pytest.mark.parametrize(
        "key, env_name",
        [
            ("messageTtlMs", "QUEUE_POLICY_DLQ_MESSAGE_TTL_MS"),
            ("maxLength", "QUEUE_POLICY_DLQ_MAX_LENGTH"),
        ],
        ids=["messageTtlMs", "maxLength"],
    )
    def test_a_large_dead_letter_bound_renders_as_an_integer_string(
        self, key, env_name
    ):
        env = literal_env(f"policyHook.deadLetterPolicy.definition.{key}=604800000")

        assert env[env_name] == "604800000"

    def test_job_level_deadline_renders_as_an_integer(self):
        # A literal on purpose: this is a pin on the shipped chart DEFAULT, so
        # reading it back out of values.yaml would assert nothing. What the
        # number has to be compatible with is asserted in
        # TestRetryBudgetFitsTheJobDeadline.
        assert hook_job()["spec"]["activeDeadlineSeconds"] == 270

    def test_job_level_backoff_limit_renders_as_an_integer(self):
        # 1, i.e. two pod attempts in total.
        assert hook_job()["spec"]["backoffLimit"] == 1

    def test_ttl_after_finished_renders_as_an_integer(self):
        assert hook_job()["spec"]["ttlSecondsAfterFinished"] == 900

    def test_zero_ttl_after_finished_omits_the_field(self):
        # 0 means "keep the pod for its logs", not "delete immediately".
        spec = hook_job("policyHook.ttlSecondsAfterFinished=0")["spec"]

        assert "ttlSecondsAfterFinished" not in spec

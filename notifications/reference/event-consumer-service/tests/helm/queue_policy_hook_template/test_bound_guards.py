# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The render guards on the event-queue policy's bounds.

The render guards are asserted through ``helm template``'s exit status and
stderr, since "fails to render" IS the contract for them and the message is the
only thing the operator gets. They cover the required broker coordinates
(pinned in ``test_policy_values.py``) plus every bound the BROKER would happily
accept and that is silently destructive: a negative ``deliveryLimit``
(rabbitmq-server#14202) and a null-or-zero ``messageTtlMs`` / ``maxLength``.
Null is guarded separately from the range in each case because Helm's ``int64``
coerces nil to 0, so ``--set ...=null`` would otherwise render a real bound of 0
rather than failing. A non-numeric KIND is
guarded separately again and for the same coercion: ``int`` maps an unparseable
string to 0 too, so ``deliveryLimit=abc`` would clear a ``>= 0`` range check and
ship a bound the operator never wrote. That check sits AFTER each null check so
that a null keeps its own distinct message, and the ordering is pinned here
rather than assumed. ``expiresMs`` is the one knob where null is legitimate --
it is the documented omit-the-bound idiom -- so it takes the type check and
neither of the others; that asymmetry is pinned too, since a null guard copied
onto it would break the idiom.

``consumerTimeoutMs`` is the third shape: null is legitimate AND it is the
default, but a small numeric value is neither omitted nor rejected by the broker
-- it is accepted and destructive, since a ``consumer-timeout`` below RabbitMQ's
documented 60000 ms floor cancels healthy consumers mid-delivery (at 0, every
consumer on every durable queue, immediately). So it carries the null idiom, the
type check, AND a range floor, and all three are pinned.
"""

import pytest

from tests.helm.queue_policy_hook_template.hook_render import (
    DEFINITION,
    ESCAPE_HATCH,
    REPORTED_KIND,
    REQUIRED_SET,
    TYPE_GUARD_FRAGMENT,
    env_names,
    helm_template,
    literal_env,
    needs_helm,
    render_error,
)

pytestmark = needs_helm

# Bound values the BROKER accepts and that are silently destructive, so the only
# place they can be stopped is the render. A null sits beside each range
# violation because Helm's `int64` coerces nil to 0: without an explicit nil
# test, `--set ...=null` renders a REAL bound of 0 rather than failing, which is
# the more dangerous half of each pair -- the operator asked for "unset".
# `consumerTimeoutMs` is the exception with no `_null` twin, and only that one:
# null is its DEFAULT and its omit-the-bound idiom, so a nil is legitimate there
# and never reaches the range check (pinned in `TestConsumerTimeoutFloor`).
# (label, --set override, the values path the message must name)
DESTRUCTIVE_BOUNDS = [
    ("deliveryLimit_negative", f"{DEFINITION}.deliveryLimit=-1", "deliveryLimit"),
    ("deliveryLimit_null", f"{DEFINITION}.deliveryLimit=null", "deliveryLimit"),
    ("messageTtlMs_zero", f"{DEFINITION}.messageTtlMs=0", "messageTtlMs"),
    ("messageTtlMs_null", f"{DEFINITION}.messageTtlMs=null", "messageTtlMs"),
    ("maxLength_zero", f"{DEFINITION}.maxLength=0", "maxLength"),
    ("maxLength_null", f"{DEFINITION}.maxLength=null", "maxLength"),
    (
        "consumerTimeoutMs_zero",
        f"{DEFINITION}.consumerTimeoutMs=0",
        "consumerTimeoutMs",
    ),
    (
        "consumerTimeoutMs_below_floor",
        f"{DEFINITION}.consumerTimeoutMs=59999",
        "consumerTimeoutMs",
    ),
]
DESTRUCTIVE_BOUND_IDS = [label for label, _, _ in DESTRUCTIVE_BOUNDS]

# The null overrides restated on their own, because their MESSAGES are the
# claim: each one has to keep the text it had before the type check existed,
# which only holds while that check sits after the nil check. Reordering the
# two is invisible otherwise -- the render still fails, just with the wrong
# explanation, sending the operator after a typo he did not make.
NULL_BOUNDS = [
    ("deliveryLimit", f"{DEFINITION}.deliveryLimit=null"),
    ("messageTtlMs", f"{DEFINITION}.messageTtlMs=null"),
    ("maxLength", f"{DEFINITION}.maxLength=null"),
]
NULL_BOUND_IDS = [label for label, _ in NULL_BOUNDS]

# Values of the wrong KIND. Helm's `int` maps any unparseable string to 0, the
# same coercion that makes the nulls above dangerous, so none of the range
# checks can see one: `deliveryLimit=abc` passes `>= 0` and ships
# `delivery-limit: 0`. `=""` is the same hazard reached by quoting rather than
# by a typo, which is the form an operator's own values file produces, so it is
# pinned on the knob whose 0 is silently destructive (`deliveryLimit`) and on
# the one whose 0 the broker rejects outright (`expiresMs`).
# (label, --set override, the values path the message must name)
NON_NUMERIC_BOUNDS = [
    ("deliveryLimit_string", f"{DEFINITION}.deliveryLimit=abc", "deliveryLimit"),
    ("messageTtlMs_string", f"{DEFINITION}.messageTtlMs=abc", "messageTtlMs"),
    ("maxLength_string", f"{DEFINITION}.maxLength=abc", "maxLength"),
    ("expiresMs_string", f"{DEFINITION}.expiresMs=abc", "expiresMs"),
    (
        "consumerTimeoutMs_string",
        f"{DEFINITION}.consumerTimeoutMs=abc",
        "consumerTimeoutMs",
    ),
    ("deliveryLimit_empty", f"{DEFINITION}.deliveryLimit=", "deliveryLimit"),
    ("expiresMs_empty", f"{DEFINITION}.expiresMs=", "expiresMs"),
    (
        "consumerTimeoutMs_empty",
        f"{DEFINITION}.consumerTimeoutMs=",
        "consumerTimeoutMs",
    ),
]
NON_NUMERIC_BOUND_IDS = [label for label, _, _ in NON_NUMERIC_BOUNDS]

# Every guarded override, for the check that has to hold across all of them: the
# escape hatch each message names actually works.
ALL_GUARDED_BOUNDS = DESTRUCTIVE_BOUNDS + NON_NUMERIC_BOUNDS
ALL_GUARDED_BOUND_IDS = [label for label, _, _ in ALL_GUARDED_BOUNDS]

# The lowest value each bound still accepts. The guards are range checks, so the
# boundary is where an off-by-one turns a legal policy into a refused render.
# (label, --set override, env var, the value it must render as)
LOWEST_LEGAL_BOUNDS = [
    (
        "deliveryLimit",
        f"{DEFINITION}.deliveryLimit=0",
        "QUEUE_POLICY_DELIVERY_LIMIT",
        "0",
    ),
    (
        "messageTtlMs",
        f"{DEFINITION}.messageTtlMs=1",
        "QUEUE_POLICY_MESSAGE_TTL_MS",
        "1",
    ),
    ("maxLength", f"{DEFINITION}.maxLength=1", "QUEUE_POLICY_MAX_LENGTH", "1"),
]
LOWEST_LEGAL_IDS = [label for label, _, _, _ in LOWEST_LEGAL_BOUNDS]


class TestDestructiveBoundGuards:
    """Bounds the broker accepts but that silently destroy events are refused.

    Nothing downstream catches any of these: the PUT succeeds, this fail-closed
    hook reports success, the release goes green, and the damage surfaces later
    as missing events with no deploy-time signal at all. `message-ttl: 0`
    expires every message the instant it is published; `max-length: 0`
    dead-letters every message on every durable queue (it can never hold one); a
    negative `delivery-limit` triggers the RabbitMQ 4.0.5-4.1.4 policy-repair
    loop (rabbitmq-server#14202), which resets the `expires` idle clock every 5 s
    so no queue ever auto-reaps; a `consumer-timeout` below RabbitMQ's documented
    60000 ms floor cancels healthy consumers mid-delivery, and at 0 cancels every
    consumer on every durable queue at once. Refusing to render is the only
    defense.

    The consumer-timeout cases sit here rather than only in
    `TestConsumerTimeoutFloor` because they share both claims below: the message
    names the knob, and it names the escape hatch. What is particular to that
    knob -- the legitimate null, the floor's own wording, the boundary from the
    legal side -- stays in its own class.
    """

    @pytest.mark.parametrize(
        "label, override, knob", DESTRUCTIVE_BOUNDS, ids=DESTRUCTIVE_BOUND_IDS
    )
    def test_the_render_fails_and_names_the_knob(self, label, override, knob):
        # `render_error` asserts the non-zero exit; the knob name is what turns
        # a stack of Helm template noise into something actionable.
        stderr = render_error(*REQUIRED_SET, override)

        assert knob in stderr

    @pytest.mark.parametrize(
        "label, override, knob", DESTRUCTIVE_BOUNDS, ids=DESTRUCTIVE_BOUND_IDS
    )
    def test_the_guard_names_the_escape_hatch(self, label, override, knob):
        stderr = render_error(*REQUIRED_SET, override)

        assert ESCAPE_HATCH in stderr

    @pytest.mark.parametrize(
        "label, override, knob", ALL_GUARDED_BOUNDS, ids=ALL_GUARDED_BOUND_IDS
    )
    def test_disabling_the_hook_bypasses_the_guard(self, label, override, knob):
        # Every message above tells the operator to disable the hook. If any
        # `fail` sat outside the `if .Values.policyHook.enabled` branch that
        # advice would be a dead end, and an operator who manages the policy
        # himself could not install the chart at all. Spans the wrong-KIND
        # overrides too (`TestNonNumericBoundGuards`): those refuse from a
        # shared named template, which is one more place a guard could end up
        # outside the branch, and it is the same claim either way.
        result = helm_template("policyHook.enabled=false", override)

        assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize(
        "label, override, env_name, expected",
        LOWEST_LEGAL_BOUNDS,
        ids=LOWEST_LEGAL_IDS,
    )
    def test_the_lowest_legal_value_still_renders(
        self, label, override, env_name, expected
    ):
        env = literal_env(override)

        assert env[env_name] == expected


class TestDeliveryLimitGuardMessages:
    """The two delivery-limit refusals are different failures and say so.

    They cannot share a message. A NEGATIVE limit is the #14202 landmine and the
    operator needs to be told why -1 is banned, or it just looks arbitrary. A
    NULL is not that at all -- it is an omission Helm silently turns into a legal
    `delivery-limit: 0`, which dead-letters every requeued message on its first
    redelivery. Handing the null case the policy-repair explanation would send
    the operator after a bug that is not there.
    """

    def test_the_negative_guard_cites_the_expires_reset(self):
        stderr = render_error(*REQUIRED_SET, f"{DEFINITION}.deliveryLimit=-1")

        assert "expires" in stderr

    def test_the_negative_guard_names_the_policy_repair_loop(self):
        # Pinned so the contrast below stays meaningful: if this phrase ever
        # left the negative message, the null test would start passing for the
        # wrong reason.
        stderr = render_error(*REQUIRED_SET, f"{DEFINITION}.deliveryLimit=-1")

        assert "policy-repair" in stderr

    def test_the_null_guard_does_not_cite_the_policy_repair_loop(self):
        stderr = render_error(*REQUIRED_SET, f"{DEFINITION}.deliveryLimit=null")

        assert "policy-repair" not in stderr

    def test_the_null_guard_explains_the_zero_coercion(self):
        # Without this the operator sees "must be an integer >= 0" against a
        # value he deliberately left unset, and has no way to know that Helm
        # turned it into a 0 rather than an omission.
        stderr = render_error(*REQUIRED_SET, f"{DEFINITION}.deliveryLimit=null")

        assert "coerces nil" in stderr


class TestNonNumericBoundGuards:
    """A value of the wrong KIND is refused, not coerced into a real bound.

    Helm's `int` does not fail on garbage -- it returns 0. So every range check
    in this template is blind to a non-numeric value: `deliveryLimit=abc`
    satisfies `>= 0` and ships `delivery-limit: 0`, the same silent destruction
    the null guards exist to stop, arrived at from the other direction. The
    operator gets no signal at all, because the render succeeds and the hook
    reports success. `expiresMs` fails differently but no better: its 0 is a
    value the BROKER rejects, so the release dies on a broker-side error that
    names neither the knob nor the typo behind it.

    An empty string is the same fault without a typo -- it is what a quoted or
    blanked-out entry in an operator's own values file produces -- so it is
    pinned alongside.
    """

    @pytest.mark.parametrize(
        "label, override, knob", NON_NUMERIC_BOUNDS, ids=NON_NUMERIC_BOUND_IDS
    )
    def test_the_render_fails_and_names_the_knob(self, label, override, knob):
        stderr = render_error(*REQUIRED_SET, override)

        assert knob in stderr

    @pytest.mark.parametrize(
        "label, override, knob", NON_NUMERIC_BOUNDS, ids=NON_NUMERIC_BOUND_IDS
    )
    def test_the_message_reports_the_kind_that_arrived(self, label, override, knob):
        # "must be a number" alone reads as nonsense against a values file that
        # plainly contains a number; the kind is what tells the operator it
        # reached the chart quoted.
        stderr = render_error(*REQUIRED_SET, override)

        assert REPORTED_KIND in stderr

    @pytest.mark.parametrize(
        "label, override, knob", NON_NUMERIC_BOUNDS, ids=NON_NUMERIC_BOUND_IDS
    )
    def test_the_guard_names_the_escape_hatch(self, label, override, knob):
        stderr = render_error(*REQUIRED_SET, override)

        assert ESCAPE_HATCH in stderr

    @pytest.mark.parametrize("knob, override", NULL_BOUNDS, ids=NULL_BOUND_IDS)
    def test_a_null_keeps_its_own_message(self, knob, override):
        # The placement claim, stated as its own test because reordering the
        # two checks does not change WHETHER the render fails -- only what it
        # says. A null that got answered with "must be a number, but got
        # <nil>" would send the operator looking for a quoting mistake in a
        # value he deliberately left unset, and would bury the thing he
        # actually needs to know: that Helm turned it into a 0.
        stderr = render_error(*REQUIRED_SET, override)

        assert TYPE_GUARD_FRAGMENT not in stderr


class TestExpiresAutoReap:
    """`expiresMs` absence is meaningful and must not degrade into a zero.

    The chart tests explicitly for nil rather than using `with`, because `with`
    treats 0 as absent -- an operator who sets 0 has to see the broker reject it
    rather than silently receive a policy with the reaper switched off.

    Null being legitimate here is what makes this the one knob with no null and
    no range guard, so the remaining check -- the value must still be a NUMBER
    -- is pinned beside the null case rather than only in
    `TestNonNumericBoundGuards`, where the asymmetry is not visible.
    """

    def test_default_ships_a_twenty_four_hour_expires(self, hook_env):
        assert hook_env["QUEUE_POLICY_EXPIRES_MS"] == "86400000"

    def test_null_omits_the_expires_variable_entirely(self):
        names = env_names("policyHook.policy.definition.expiresMs=null")

        assert "QUEUE_POLICY_EXPIRES_MS" not in names

    def test_a_non_numeric_value_is_refused_even_though_null_is_accepted(self):
        # Deliberately adjacent to the test above, because the two together are
        # the claim. Exempting `expiresMs` from the null guard is a statement
        # about NIL only; it is easy to read as "this knob is unguarded" and
        # drop the type check with it. A string is not an omission -- Helm
        # coerces it to 0, and `expires: 0` is rejected by the broker, so the
        # release fails either way. The difference is whether the operator is
        # told which value he got wrong.
        stderr = render_error(*REQUIRED_SET, f"{DEFINITION}.expiresMs=abc")

        assert "expiresMs" in stderr

    def test_null_leaves_the_other_definition_knobs_intact(self):
        # Omission must be surgical: the rest of the policy still ships.
        env = literal_env("policyHook.policy.definition.expiresMs=null")

        assert env["QUEUE_POLICY_MESSAGE_TTL_MS"] == "86400000"

    def test_zero_is_forwarded_rather_than_silently_dropped(self):
        env = literal_env("policyHook.policy.definition.expiresMs=0")

        assert env["QUEUE_POLICY_EXPIRES_MS"] == "0"


class TestConsumerTimeoutFloor:
    """`consumerTimeoutMs` carries the null idiom AND a floor, unlike any other.

    It is the only bound where a small numeric value is neither omitted nor
    rejected: the broker ACCEPTS a `consumer-timeout` below its own documented
    60000 ms floor and then cancels healthy consumers mid-delivery. At 0 that is
    every consumer on every durable queue, immediately, on first delivery -- a
    permanent kill/reconnect loop across all clients, while the hook Job reports
    success and the release goes green. Nothing downstream catches it, so the
    render is the only place it can be stopped.

    Null is the DEFAULT here, not merely permitted: absent the key, the broker's
    own default applies, which is the behaviour every existing deployment has.
    So the omission is pinned as hard as the floor -- a render that started
    shipping a key would retune the ack timeout on every matched queue of every
    installation, unasked.

    The floor stops at the upstream hard bound. The softer ">= 300000 (5
    minutes)" recommendation and the prefetch-aware sizing formula stay guidance
    in values.yaml, because the safe value depends on the client's per-message
    processing time the chart cannot see -- so 60000 must still render.

    Only what is particular to this knob lives here. The two claims it shares
    with every other destructive bound -- the refusal names the knob, and it
    names `policyHook.enabled=false` -- are parameterized over
    `DESTRUCTIVE_BOUNDS`, which carries the below-floor cases.
    """

    def test_the_default_omits_the_variable_entirely(self, hook_env):
        assert "QUEUE_POLICY_CONSUMER_TIMEOUT_MS" not in hook_env

    def test_an_explicit_null_omits_the_variable_entirely(self):
        # Same as the default, but reached by an operator writing it out --
        # which is the form that would break first if the nil test were ever
        # swapped for a `with`.
        names = env_names(f"{DEFINITION}.consumerTimeoutMs=null")

        assert "QUEUE_POLICY_CONSUMER_TIMEOUT_MS" not in names

    def test_a_set_value_renders_as_an_integer_string(self):
        # Helm parses YAML ints as float64, so a `| quote` without `| int64`
        # would render "3e+05" and the broker would reject the whole policy.
        env = literal_env(f"{DEFINITION}.consumerTimeoutMs=300000")

        assert env["QUEUE_POLICY_CONSUMER_TIMEOUT_MS"] == "300000"

    def test_the_floor_itself_still_renders(self):
        # The boundary, from the legal side: 60000 is below the RECOMMENDED
        # 300000 and is still the operator's call to make, so the guard must
        # enforce the hard floor only.
        env = literal_env(f"{DEFINITION}.consumerTimeoutMs=60000")

        assert env["QUEUE_POLICY_CONSUMER_TIMEOUT_MS"] == "60000"

    def test_one_millisecond_below_the_floor_is_refused(self):
        # The boundary from the other side. Stated separately from the
        # parameterized destructive-bound cases because an off-by-one in the
        # comparison is exactly what would let an unsupported value through
        # while every other case still failed.
        stderr = render_error(*REQUIRED_SET, f"{DEFINITION}.consumerTimeoutMs=59999")

        assert "must be an integer >= 60000" in stderr

    def test_the_refusal_says_what_a_low_value_does(self):
        # Without the reason the floor reads as an arbitrary ban and the next
        # operator reaches for a way around it.
        stderr = render_error(*REQUIRED_SET, f"{DEFINITION}.consumerTimeoutMs=0")

        assert "cancels healthy consumers" in stderr

    def test_the_refusal_names_the_null_way_out(self):
        # The operator who hit this floor usually wanted the broker default,
        # and `null` is how he gets it -- but nothing else in the message says
        # so, and the values path is not self-describing.
        stderr = render_error(*REQUIRED_SET, f"{DEFINITION}.consumerTimeoutMs=0")

        assert "null to omit the key" in stderr

    def test_the_refusal_points_at_the_sizing_input(self):
        # "Pick a bigger number" is not actionable alone; the prefetch count is
        # the half of the sizing the operator cannot guess.
        stderr = render_error(*REQUIRED_SET, f"{DEFINITION}.consumerTimeoutMs=0")

        assert "durable_consumer_prefetch_count" in stderr

    def test_a_null_is_not_answered_with_the_type_guard(self):
        # The placement claim, as for `expiresMs`: null is legitimate here, so
        # it must render rather than trip the shared "must be a number" check.
        result = helm_template(*REQUIRED_SET, f"{DEFINITION}.consumerTimeoutMs=null")

        assert result.returncode == 0, result.stderr

    def test_a_non_numeric_value_is_refused_even_though_null_is_accepted(self):
        # Deliberately adjacent to the test above, because the two together are
        # the claim. Exempting the knob from the NIL guard is easy to read as
        # "this knob is unguarded"; a string is not an omission, and Helm
        # coerces it to 0 -- the single worst value in the range.
        stderr = render_error(*REQUIRED_SET, f"{DEFINITION}.consumerTimeoutMs=abc")

        assert "consumerTimeoutMs" in stderr

    def test_the_type_guard_names_this_knobs_own_consequence(self):
        # The shared type guard enumerates what a coerced 0 means for each
        # bound. Without this knob's entry the operator is told about
        # deliveryLimit and expiresMs and left to work out that HIS typo means
        # every consumer gets cancelled.
        stderr = render_error(*REQUIRED_SET, f"{DEFINITION}.consumerTimeoutMs=abc")

        assert "cancels every consumer on every durable queue" in stderr

    def test_a_set_value_leaves_the_other_definition_knobs_intact(self):
        env = literal_env(f"{DEFINITION}.consumerTimeoutMs=300000")

        assert env["QUEUE_POLICY_MESSAGE_TTL_MS"] == "86400000"

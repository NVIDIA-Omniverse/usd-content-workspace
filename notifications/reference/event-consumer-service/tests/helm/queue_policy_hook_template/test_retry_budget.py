# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The script's retry budget fits inside the Job's deadline.

The Job's ``activeDeadlineSeconds`` and the script's own retry budget are two
halves of one number and are pinned together here (see
``TestRetryBudgetFitsTheJobDeadline``): the deadline exists so the script's
diagnostic is what an operator sees, which only holds while the script can spend
its whole budget -- every call it can make -- inside it.
"""

from public_scripts import apply_queue_policy
from tests.helm.queue_policy_hook_template.hook_render import hook_job, needs_helm

pytestmark = needs_helm

# Kubernetes' initial back-off between failed pod attempts of a Job. It doubles
# from there, but the deadline below is reached long before a third attempt
# could be scheduled, so the first interval is the only one that counts.
POD_RETRY_BACKOFF_SECONDS = 10


def _script_worst_case_seconds() -> float:
    """Wall clock the apply module can burn in a single pod, worst case.

    Derived from the module's OWN constants rather than re-typed here, so the
    chart-side deadline is the only fixed number in the comparison and a retuned
    retry budget moves this with it.
    """
    per_attempt = (
        apply_queue_policy._TIMEOUT.connect_timeout
        + apply_queue_policy._TIMEOUT.read_timeout
    )
    attempts = apply_queue_policy._MAX_ATTEMPTS
    # tenacity waits BETWEEN attempts, not after the last one, and
    # `wait_random_exponential(max=...)` caps each of those waits.
    per_call = (
        attempts * per_attempt
        + (attempts - 1) * apply_queue_policy._MAX_BACKOFF_SECONDS
    )
    # The list GET fails open and falls through to the PUTs (see
    # `read_policies`), so every call's budget adds rather than sharing one.
    # The call count is the module's own, which its tests pin to what a run
    # with both policies actually does.
    return apply_queue_policy._MAX_CALLS * per_call


class TestRetryBudgetFitsTheJobDeadline:
    """The script's retry budget and the Job's deadline are one number, split.

    `activeDeadlineSeconds` exists so a broker outage fails the release instead
    of hanging it. But it kills the pod with a bare `DeadlineExceeded`, which
    says nothing about WHY the broker would not answer; the script's own logged
    error is the only useful diagnostic, and an operator sees it only if the
    script can spend its ENTIRE retry budget and still report before the
    deadline lands. Either side can be retuned without the other noticing, and
    the mismatch stays invisible until the day a broker is actually down --
    which is the one day the diagnostic is needed. So the relationship is
    asserted here rather than left to the comments in values.yaml.
    """

    def test_one_pod_run_finishes_inside_the_deadline(self):
        deadline = hook_job()["spec"]["activeDeadlineSeconds"]

        assert _script_worst_case_seconds() < deadline

    def test_every_pod_attempt_fits_inside_the_deadline(self):
        # The deadline spans ALL pod attempts, so backoffLimit buys nothing
        # unless the deadline covers the retries too -- the extra attempts are
        # simply cut off mid-run, and the last one dies without reporting.
        spec = hook_job()["spec"]
        attempts = spec["backoffLimit"] + 1
        elapsed = (
            attempts * _script_worst_case_seconds()
            + (attempts - 1) * POD_RETRY_BACKOFF_SECONDS
        )

        assert elapsed <= spec["activeDeadlineSeconds"]

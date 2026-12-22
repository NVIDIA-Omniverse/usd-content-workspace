# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Scaffolding-integrity tests for this directory's shared render helper.

Every chart test here renders through a helper that shells out to `helm
template` -- a local `_render`, or one in a helper module beside the test, such
as `observability_render.py` or `http_proxy_streaming_template/proxy_routes.py`
-- and every one of those helpers has to switch the queue-policy hook Job
off first -- it is enabled by default and its broker values have no defaults, so
a bare render fails. That switch now comes from
:func:`tests.helm.conftest.disable_policy_hook` instead of being pasted into
each module.

Both halves of the hoist can be lost silently, which is why they are pinned:

- **A module that re-pastes the literal `--set`** keeps passing, so nothing
  would report the duplication creeping back.
- **A module that disables the hook AFTER its own `extra_set` overrides** also
  keeps passing, because no test here overrides `policyHook` today. helm takes
  the LAST `--set` for a key, so that ordering is what lets a future test
  override the hook at all; reversed, its override would be silently discarded
  and the test would assert against the wrong render.
"""

import ast
from pathlib import Path

HELM_TESTS = Path(__file__).resolve().parent

# The package that owns the hook itself: it renders the hook ON, spells the
# escape hatch out as its subject matter, and is not one of the helpers.
HOOK_OWNER = HELM_TESTS / "queue_policy_hook_template"

DISABLE_HELPER = "disable_policy_hook"
ESCAPE_HATCH_LITERAL = "policyHook.enabled=false"

# The number of render modules at the time of the hoist. A floor, so a scan that
# quietly matched nothing cannot satisfy the checks below vacuously.
MINIMUM_RENDER_MODULES = 14

# Render helpers that live in a helper module beside their tests rather than in
# a top-level `test_*.py`, as paths relative to this directory. Asserted to be
# among the ones the scan reads, so that a scan narrowed back to the top-level
# test modules cannot drop them while still clearing the floor above.
KNOWN_HELPER_RENDER_MODULES = {
    "observability_render.py",
    "http_proxy_streaming_template/proxy_routes.py",
}


def _renders_the_chart(source: str) -> bool:
    # Matched on the pieces rather than on one `"helm", "template"` literal:
    # several helpers build that argv across multiple lines.
    return "subprocess.run" in source and '"helm"' in source and '"template"' in source


def _render_modules() -> list[Path]:
    """Modules here, at any depth, that shell out to `helm template`.

    Every module counts, not only `test_*.py` ones, because a render helper can
    live in a helper module beside the tests that call it. The hook owner's
    package and this module are left out.
    """
    return sorted(
        path
        for path in HELM_TESTS.rglob("*.py")
        if HOOK_OWNER not in path.parents
        and path != Path(__file__).resolve()
        and _renders_the_chart(path.read_text())
    )


def _relative(path: Path) -> str:
    """`path` relative to this directory, so a failure names the package too."""
    return path.relative_to(HELM_TESTS).as_posix()


def _statement_index(body: list[ast.stmt], predicate) -> int | None:
    return next((i for i, stmt in enumerate(body) if predicate(stmt)), None)


def _is_disable_call(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Name)
        and stmt.value.func.id == DISABLE_HELPER
    )


def _is_extra_set_loop(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.For)
        and isinstance(stmt.iter, ast.Name)
        and stmt.iter.id == "extra_set"
    )


class TestThePolicyHookDisableStaysHoisted:
    """One shared helper, called before each caller's own `--set` overrides."""

    def test_the_scan_sees_the_render_modules(self):
        # Guards the checks below from passing for the wrong reason: a scan that
        # matched no module would report nothing wrong with any of them, and
        # one that read only the top-level test modules would miss the helpers
        # that live in a module beside their tests.
        modules = _render_modules()

        assert len(modules) >= MINIMUM_RENDER_MODULES
        assert {_relative(path) for path in modules} >= KNOWN_HELPER_RENDER_MODULES

    def test_every_render_module_uses_the_shared_disable_helper(self):
        missing = [
            _relative(path)
            for path in _render_modules()
            if DISABLE_HELPER not in path.read_text()
        ]

        assert missing == [], (
            f"{missing} render the chart without {DISABLE_HELPER}() from "
            f"tests/helm/conftest.py; a bare render fails on the hook's "
            f"required broker values"
        )

    def test_no_render_module_re_pastes_the_escape_hatch(self):
        pasted = [
            _relative(path)
            for path in _render_modules()
            if ESCAPE_HATCH_LITERAL in path.read_text()
        ]

        assert pasted == [], (
            f"{pasted} spell {ESCAPE_HATCH_LITERAL!r} out again instead of "
            f"calling {DISABLE_HELPER}(); that is the duplication the hoist "
            f"removed"
        )

    def test_the_disable_lands_before_the_callers_own_overrides(self):
        reversed_helpers = []
        for path in _render_modules():
            for node in ast.walk(ast.parse(path.read_text())):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                disable_at = _statement_index(node.body, _is_disable_call)
                if disable_at is None:
                    continue
                overrides_at = _statement_index(node.body, _is_extra_set_loop)
                if overrides_at is None or disable_at > overrides_at:
                    reversed_helpers.append(f"{_relative(path)}::{node.name}")

        assert reversed_helpers == [], (
            f"{reversed_helpers} disable the hook at or after applying "
            f"extra_set; helm takes the last --set, so an explicit policyHook "
            f"override from a test would be discarded"
        )

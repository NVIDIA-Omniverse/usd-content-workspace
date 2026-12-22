#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Convert JUnit XML test reports into one omni-github test-result artifact.

The artifact is a directory holding

    omni-github-test-results-upload.json   the manifest, listing the result files
    _testoutput/test_results.json          one row per test

in omni-github's v1 result format. Every row carries `test_category` and
`reliability_class`, and every failed row a `failure_layer`, so the rows are
valid against the stricter producer profile as well as the base format.

It reads the JUnit written by cargo-nextest, pytest (--junitxml) and vitest
(the junit reporter). A test that appears more than once in one artifact is
reported once: durations are summed and the worst outcome wins.

Standard library only, so it runs on a bare runner. A missing report is not an
error: the test step has already failed when it wrote none, and failing again
here would only hide that.
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Iterable, Sequence

MANIFEST_NAME = "omni-github-test-results-upload.json"
RESULT_PATH = "_testoutput/test_results.json"
TEST_CATEGORIES = ("unit", "integration", "e2e", "smoke")
RELIABILITY_CLASSES = ("stable", "flaky", "known-failure-rate", "experimental")
MAX_TEST_ID = 512
MAX_MESSAGE = 4096
# Worst outcome first when a test appears in several testcases.
OUTCOME_RANK = {"error": 3, "failure": 2, "skipped": 1}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _test_id(testcase: ET.Element) -> str:
    name = (testcase.get("name") or "").strip()
    classname = (testcase.get("classname") or "").strip()
    if not name:
        raise ValueError("a JUnit testcase has no name")
    test_id = f"{classname}::{name}" if classname else name
    if len(test_id) > MAX_TEST_ID:
        # Keep the end, which names the test; the start is the module path.
        test_id = "…" + test_id[-(MAX_TEST_ID - 1) :]
    return test_id


def _duration(testcase: ET.Element) -> float:
    raw = testcase.get("time") or "0"
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    return value if math.isfinite(value) and value >= 0 else 0.0


def _message(elements: Sequence[ET.Element]) -> str | None:
    parts: list[str] = []
    for element in elements:
        for value in (element.get("message"), element.text):
            part = (value or "").strip()
            if part and part not in parts:
                parts.append(part)
    text = "\n".join(parts)
    if not text:
        return None
    return text if len(text) <= MAX_MESSAGE else text[: MAX_MESSAGE - 1] + "…"


def _patterns(lines: str) -> list[re.Pattern[str]]:
    return [re.compile(line.strip()) for line in lines.splitlines() if line.strip()]


def _category_overrides(lines: str) -> list[tuple[re.Pattern[str], str]]:
    """Parse `<regex>=<category>` lines; the first matching regex wins."""
    overrides = []
    for line in lines.splitlines():
        line = line.strip()
        if not line:
            continue
        pattern, sep, category = line.rpartition("=")
        if not sep or category not in TEST_CATEGORIES:
            raise ValueError(
                f"category override {line!r} is not <regex>=<one of {', '.join(TEST_CATEGORIES)}>"
            )
        overrides.append((re.compile(pattern), category))
    return overrides


def build_rows(
    testcases: Iterable[ET.Element],
    *,
    test_category: str,
    category_overrides: Sequence[tuple[re.Pattern[str], str]] = (),
    flaky: Sequence[re.Pattern[str]] = (),
) -> list[dict[str, object]]:
    grouped: dict[str, list[ET.Element]] = {}
    for testcase in testcases:
        grouped.setdefault(_test_id(testcase), []).append(testcase)

    rows = []
    for test_id, cases in grouped.items():
        outcomes = [
            (_local(child.tag), child)
            for case in cases
            for child in case
            if _local(child.tag) in OUTCOME_RANK
        ]
        category = next(
            (c for pattern, c in category_overrides if pattern.search(test_id)),
            test_category,
        )
        row: dict[str, object] = {
            "test_id": test_id,
            "passed": not outcomes,
            "duration": round(sum(_duration(case) for case in cases), 6),
            "test_category": category,
            "reliability_class": (
                "flaky" if any(p.search(test_id) for p in flaky) else "stable"
            ),
        }
        if outcomes:
            worst = max(outcomes, key=lambda item: OUTCOME_RANK[item[0]])[0]
            row["passed"] = False
            if worst == "skipped":
                row["skipped"] = True
                reason = _message([e for n, e in outcomes if n == "skipped"])
                if reason:
                    row["skip_reason"] = reason
            else:
                # The suites here have no way to tell an infrastructure fault
                # from a code fault, so every failure is attributed to the code.
                row["failure_layer"] = "code"
                if worst == "error":
                    row["error"] = True
                message = _message([e for n, e in outcomes if n != "skipped"])
                if message:
                    row["message"] = message
        rows.append(row)
    return rows


def check_row(row: dict[str, object]) -> None:
    """The producer-profile rules, so a bad row fails here and not on ingestion."""
    test_id = row["test_id"]
    if row["test_category"] not in TEST_CATEGORIES:
        raise ValueError(f"{test_id}: test_category {row['test_category']!r}")
    if row["reliability_class"] not in RELIABILITY_CLASSES:
        raise ValueError(f"{test_id}: reliability_class {row['reliability_class']!r}")
    duration = row["duration"]
    if not isinstance(duration, (int, float)) or not 0 <= duration <= 86400:
        raise ValueError(f"{test_id}: duration {duration!r}")
    passed, skipped, error = row["passed"], row.get("skipped"), row.get("error")
    if passed and (skipped or error):
        raise ValueError(f"{test_id}: passed together with skipped or error")
    if skipped and error:
        raise ValueError(f"{test_id}: skipped together with error")
    if not passed and not skipped and "failure_layer" not in row:
        raise ValueError(f"{test_id}: a failed row needs failure_layer")


def read_testcases(paths: Sequence[Path]) -> list[ET.Element]:
    testcases: list[ET.Element] = []
    for path in paths:
        root = ET.parse(path).getroot()
        if _local(root.tag) not in {"testsuite", "testsuites"}:
            raise ValueError(f"{path}: unexpected JUnit root element <{_local(root.tag)}>")
        testcases.extend(e for e in root.iter() if _local(e.tag) == "testcase")
    return testcases


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--junit",
        required=True,
        help="JUnit XML files or glob patterns, one per line.",
    )
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--test-tool-id", required=True)
    parser.add_argument("--platform", default="linux-x86_64")
    parser.add_argument("--config", default="release")
    parser.add_argument("--test-category", default="unit", choices=TEST_CATEGORIES)
    parser.add_argument(
        "--category-overrides",
        default="",
        help="Lines of <regex>=<category>, matched against the test id.",
    )
    parser.add_argument(
        "--flaky",
        default="",
        help="Lines of regexes; matching tests are reported as flaky.",
    )
    parser.add_argument(
        "--summary-title",
        default="",
        help="Append a short result table under this heading to the job summary.",
    )
    args = parser.parse_args(argv)

    if not args.junit.strip():
        print("No JUnit report configured for this suite; nothing to publish.")
        return 0

    paths: list[Path] = []
    for pattern in (line.strip() for line in args.junit.splitlines()):
        if pattern:
            paths.extend(Path(p) for p in sorted(glob.glob(pattern, recursive=True)))
    if not paths:
        print(
            f"::warning title=omni-github test results::No JUnit report matches {args.junit!r};"
            " nothing to publish."
        )
        return 0

    try:
        rows = build_rows(
            read_testcases(paths),
            test_category=args.test_category,
            category_overrides=_category_overrides(args.category_overrides),
            flaky=_patterns(args.flaky),
        )
        for row in rows:
            check_row(row)
    except (ET.ParseError, OSError, ValueError, re.error) as exc:
        print(f"::error title=omni-github test results::{exc}")
        return 1
    if not rows:
        print(f"::warning title=omni-github test results::{', '.join(map(str, paths))} list no tests.")
        return 0

    result = {
        "result_schema_version": 1,
        "test_tool_id": args.test_tool_id,
        "app": {"platform": args.platform, "config": args.config},
        "tests": rows,
    }
    manifest = {"schema_version": 1, "result_paths": [RESULT_PATH]}
    (args.output_root / RESULT_PATH).parent.mkdir(parents=True, exist_ok=True)
    (args.output_root / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n")
    (args.output_root / RESULT_PATH).write_text(json.dumps(result, indent=2) + "\n")

    counts = {"passed": 0, "failed": 0, "skipped": 0}
    for row in rows:
        counts["passed" if row["passed"] else "skipped" if row.get("skipped") else "failed"] += 1
    print(
        f"{len(rows)} tests from {len(paths)} report(s): {counts['passed']} passed,"
        f" {counts['failed']} failed, {counts['skipped']} skipped -> {args.output_root}"
    )
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and args.summary_title:
        failed = [r["test_id"] for r in rows if not r["passed"] and not r.get("skipped")]
        lines = [
            f"### {args.summary_title}",
            "",
            f"{counts['passed']} passed, {counts['failed']} failed, {counts['skipped']} skipped"
            f" ({args.test_tool_id}).",
        ]
        if failed:
            lines += ["", "Failed:", ""] + [f"- `{t}`" for t in failed[:50]]
            if len(failed) > 50:
                lines.append(f"- … and {len(failed) - 50} more")
        with open(summary, "a", encoding="utf-8") as out:
            out.write("\n".join(lines) + "\n\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

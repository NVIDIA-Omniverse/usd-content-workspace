# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Summarize one k8s-matrix cell into evidence.json, junit.xml and summary.md.

Reads what run-cell.sh left in --out: steps.tsv, kubectl-version.json,
nodes.json, helm-releases.json, images.json and the helm test log. Missing
files (a cell that failed early) leave their fields empty rather than failing.
docs/plc/platform-qualification.md cites evidence.json from these runs.
"""

import argparse
import datetime
import json
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path

# pytest -v prints "file.py::test_name" and, once the test ends, its outcome:
# on the same line, or (with --log-cli-level, as the chart runs it) on a later
# line after the live log output.
NODE = re.compile(r"(?P<file>[\w./-]+\.py)::(?P<name>\w+)(?:\[[^\]]*\])?")
OUTCOME = re.compile(r"\b(?P<outcome>PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b")


def load(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def smoke_results(log):
    tests = {}
    try:
        lines = Path(log).read_text(errors="replace").splitlines()
    except OSError:
        return []
    current = None
    for line in lines:
        node = NODE.search(line)
        if node and not line.lstrip().startswith(("FAILED ", "ERROR ")):
            current = (node["file"], node["name"])
            line = line[node.end():]
        outcome = OUTCOME.search(line)
        if current and outcome:
            tests[current] = outcome["outcome"].lower()
            current = None
    return [{"file": f, "name": n, "outcome": o} for (f, n), o in tests.items()]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--cell", required=True)
    parser.add_argument("--node-image", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--smoke-log", required=True)
    args = parser.parse_args()
    out = Path(args.out)

    steps = []
    if (out / "steps.tsv").exists():
        for line in (out / "steps.tsv").read_text().splitlines():
            name, outcome, seconds = line.split("\t")
            steps.append({"name": name, "outcome": outcome, "seconds": int(seconds)})

    version = load(out / "kubectl-version.json", {})
    nodes = load(out / "nodes.json", {}).get("items", [])
    node = nodes[0]["status"]["nodeInfo"] if nodes else {}
    releases = load(out / "helm-releases.json", [])
    images = load(out / "images.json", [])
    smoke = smoke_results(args.smoke_log)
    # A cell passes only on evidence: every step passed, and the smoke log shows tests that ran and none failed.
    passed = (
        bool(steps)
        and all(s["outcome"] == "pass" for s in steps)
        and any(t["outcome"] == "passed" for t in smoke)
        and not any(t["outcome"] in ("failed", "error") for t in smoke)
    )

    run_url = None
    if os.environ.get("GITHUB_RUN_ID"):
        run_url = "{}/{}/actions/runs/{}/attempts/{}".format(
            os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
            os.environ.get("GITHUB_REPOSITORY", ""),
            os.environ["GITHUB_RUN_ID"],
            os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
        )

    evidence = {
        "schema": "k8s-matrix-evidence/1",
        "date_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "cell": args.cell,
        "result": "pass" if passed else "fail",
        "run_url": run_url,
        "git_sha": os.environ.get("GITHUB_SHA"),
        "source": args.source,
        "kubernetes": {
            "server": version.get("serverVersion", {}).get("gitVersion"),
            "node_image": args.node_image,
            "kubelet": node.get("kubeletVersion"),
            "container_runtime": node.get("containerRuntimeVersion"),
            "os_image": node.get("osImage"),
            "kernel": node.get("kernelVersion"),
            "architecture": node.get("architecture"),
            "kind": (out / "kind-version.txt").read_text().strip() if (out / "kind-version.txt").exists() else None,
        },
        "backend": {
            "object_store": "rustfs (S3-compatible), versioned bucket",
            "metadata_db": "PostgreSQL 16",
        },
        "releases": [
            {"name": r.get("name"), "chart": r.get("chart"), "app_version": r.get("app_version"), "status": r.get("status")}
            for r in releases
        ],
        "images": images,
        "steps": steps,
        "smoke_tests": smoke,
    }
    (out / "evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")

    suite = ET.Element("testsuite", name=f"k8s-matrix-{args.cell}")
    for s in steps:
        case = ET.SubElement(suite, "testcase", classname=f"k8s-matrix.{args.cell}.steps", name=s["name"], time=str(s["seconds"]))
        if s["outcome"] != "pass":
            ET.SubElement(case, "failure", message=f"{s['name']} failed; see logs/{s['name']}.log")
    for t in smoke:
        case = ET.SubElement(suite, "testcase", classname=f"k8s-matrix.{args.cell}.smoke.{Path(t['file']).stem}", name=t["name"])
        if t["outcome"] in ("failed", "error"):
            ET.SubElement(case, "failure", message=t["outcome"])
        elif t["outcome"] in ("skipped", "xfail"):
            ET.SubElement(case, "skipped")
    cases = list(suite)
    suite.set("tests", str(len(cases)))
    suite.set("failures", str(sum(1 for c in cases if c.find("failure") is not None)))
    suite.set("skipped", str(sum(1 for c in cases if c.find("skipped") is not None)))
    ET.ElementTree(suite).write(out / "junit.xml", encoding="utf-8", xml_declaration=True)

    counts = {}
    for t in smoke:
        counts[t["outcome"]] = counts.get(t["outcome"], 0) + 1
    k8s = evidence["kubernetes"]
    lines = [
        f"### Cell `{args.cell}`: {'PASS' if passed else 'FAIL'}",
        "",
        f"- Kubernetes: {k8s['server']} (node {k8s['node_image'].split('@')[0]}, {k8s['container_runtime']}, {k8s['architecture']})",
        f"- Source: {args.source}",
        "- Releases: " + ", ".join(f"{r['chart']} (app {r['app_version']}, {r['status']})" for r in evidence["releases"]),
        "- Smoke tests: " + (", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "none parsed"),
        "",
        "| Step | Result | Seconds |",
        "| --- | --- | ---: |",
        *[f"| {s['name']} | {s['outcome']} | {s['seconds']} |" for s in steps],
        "",
        "| Image | Digest or ID |",
        "| --- | --- |",
        *[f"| `{i.get('ref')}` | `{(i.get('repo_digests') or [i.get('id')])[0]}` |" for i in images],
        "",
    ]
    (out / "summary.md").write_text("\n".join(lines))


if __name__ == "__main__":
    main()

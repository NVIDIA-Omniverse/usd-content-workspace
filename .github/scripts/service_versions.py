#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Check or refresh the service version tables with Python 3.11 or newer."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib

ROOT = Path(__file__).resolve().parents[2]
DOC = Path("docs/overview/service_versions.md")
SKILL = Path("skills/usd-content-workspace-expert/references/versions-source-snapshot.md")
BEGIN = "<!-- BEGIN generated service versions -->"
END = "<!-- END generated service versions -->"

# Keys follow the publishing inventory. Display names follow the build guide.
SERVICES = {
    "storage-service": ("Storage Service (includes Metadata)", "storage/reference/storage-service/Cargo.toml"),
    "auto-discovery-service": ("Auto Discovery", "discovery/reference/discovery-service/operator/Cargo.toml"),
    "notifications-publisher-service": ("Event Aggregation", "notifications/reference/event-aggregation-service/pyproject.toml"),
    "notifications-consumer-service": ("Event Consumer", "notifications/reference/event-consumer-service/pyproject.toml"),
    "envoy-auth-extension": ("Envoy auth extension", "permissions/reference/envoy-auth-extension/Cargo.toml"),
    "microsoft-graph-userinfo-service": ("Microsoft Graph User Info", "user-identity/reference/microsoft-graph-userinfo-service/Cargo.toml"),
    "permission-service": ("Permission Service", "permissions/reference/permission-service/Cargo.toml"),
    "permission-ui": ("Permission UI", "permissions/reference/permission-ui/package.json"),
    "storage-navigator": ("Storage Navigator UI", "examples/navigator-ui/package.json"),
    "thumbnail-service": ("Thumbnail Service and task worker", "thumbnails/reference/thumbnail-service/Cargo.toml"),
}
# A crate that stops inheriting its workspace version needs a separate source.
INHERITED = [
    "storage/reference/storage-service/storage-service/Cargo.toml",
    "permissions/reference/envoy-auth-extension/crates/envoy-auth-extension/Cargo.toml",
    "permissions/reference/permission-service/crates/permission-service/Cargo.toml",
    "user-identity/reference/microsoft-graph-userinfo-service/crates/microsoft-graph-userinfo-service/Cargo.toml",
    "thumbnails/reference/thumbnail-service/crates/service/Cargo.toml",
    "thumbnails/reference/thumbnail-service/crates/task-worker/Cargo.toml",
]
RELATED = [
    ("Static Discovery chart", "discovery/reference/discovery-service/chart/VERSION.toml"),
    ("Filesystem Storage example", "storage/api/filesystem_example/pyproject.toml"),
    ("Storage Navigator CLI", "examples/navigator-cli/package.json"),
    ("Storage Permission UI", "permissions/reference/storage-permission-ui/package.json"),
    ("Notification common", "notifications/reference/common/pyproject.toml"),
    ("Observability", "common/observability/Cargo.toml"),
    ("URL normalizer", "common/url-normalizer/Cargo.toml"),
]
GUIDES = [
    ("Live Edit", "docs/getting_started/full/live-edit.md", r"git clone .*?--branch (\S+) "),
    ("USD Search", "docs/getting_started/full/usd-search.md", r"helm pull usdsearch/usdsearch --version (\S+) "),
]


def ensure_python():
    """Some development hosts still default to Python 3.10."""
    if sys.version_info < (3, 11):
        python = shutil.which("python3.11") or shutil.which("python3.12")
        if not python:
            sys.exit("Service version checks require Python 3.11 or newer.")
        os.execv(python, [python, "-B", *sys.argv])


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True)


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def staged(path):
    return git("show", f":{path}")


def version(path, text):
    if path.endswith(".json"):
        return json.loads(text)["version"]
    data = tomllib.loads(text)
    if path.endswith("Cargo.toml"):
        return data.get("package", data.get("workspace", {}).get("package", {}))["version"]
    if path.endswith("pyproject.toml"):
        return (data["project"] if "project" in data else data["tool"]["poetry"])["version"]
    return data["version"]


def inventory(load):
    published = json.loads(load(".github/ngc-publish.json"))["components"]
    missing = published.keys() - SERVICES.keys()
    if missing:
        raise ValueError(f"Add version sources for {sorted(missing)} to SERVICES")
    for path in INHERITED:
        if tomllib.loads(load(path)).get("package", {}).get("version") != {"workspace": True}:
            raise ValueError(f"{path}: expected version.workspace = true, review the version source")
    rows = []
    for name, path in [*SERVICES.values(), *RELATED]:
        try:
            value = version(path, load(path))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{path}: cannot determine declared version ({exc})") from exc
        rows.append((name, value, path))
    for name, path, pattern in GUIDES:
        matches = re.findall(pattern, load(path))
        if len(matches) != 1:
            raise ValueError(f"{path}: expected one {name} guide pin")
        rows.append((name + " (external guide pin)", matches[0], path))
    for _, value, path in rows:
        if not isinstance(value, str) or not re.fullmatch(r"v?\d+\.\d+\.\d+[a-zA-Z0-9.+-]*", value):
            raise ValueError(f"{path}: invalid version {value!r}")
    return rows


def table(page, rows):
    lines = [BEGIN, "", "| Component | Source version | Declared in |", "| --- | --- | --- |"]
    for name, value, path in rows:
        link = os.path.relpath(path, page.parent)
        lines.append(f"| {name} | `{value}` | [{Path(path).name}]({link}) |")
    return "\n".join([*lines, "", END])


def changes(load):
    rows = inventory(load)
    updates = {}
    for page in (DOC, SKILL):
        original = load(page)
        if original.count(BEGIN) != 1 or original.count(END) != 1 or original.index(BEGIN) > original.index(END):
            raise ValueError(f"{page}: missing, duplicated or reversed table markers")
        updated = original.split(BEGIN)[0] + table(page, rows) + original.split(END)[1]
        if original != updated:
            updates[page] = updated
    return updates


def main():
    ensure_python()
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="refresh from the working tree")
    mode.add_argument("--stage", action="store_true", help="refresh from the Git index and stage the tables")
    args = parser.parse_args()
    updates = changes(staged if args.stage else read)
    if not updates:
        return 0
    if not (args.write or args.stage):
        print("Stale service versions in", *updates, sep="\n  ", file=sys.stderr)
        print("Run python3.11 .github/scripts/service_versions.py --write and commit both tables.", file=sys.stderr)
        return 1
    for page in updates:
        if (ROOT / page).is_symlink() or (args.stage and read(page) != staged(page)):
            raise ValueError(f"{page}: refusing to overwrite a symlink or unstaged edits")
    for page, text in updates.items():
        (ROOT / page).write_text(text, encoding="utf-8")
        print(f"Updated {page}")
    if args.stage:
        git("add", "--", *updates)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"Service version check failed: {error}")

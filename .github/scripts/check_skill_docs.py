#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Keep the workspace skill's task index aligned with the published guide."""

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXPERT = ROOT / "skills/usd-content-workspace-expert"
INDEX = EXPERT / "references/developer-guide.md"


def links(page):
    return {
        (page.parent / target).resolve()
        for target in re.findall(r"\]\(([^#:)\s]+)(?:#[^)]*)?\)", page.read_text(encoding="utf-8"))
    }


def main():
    pages = set()
    for directory, dirs, files in os.walk(ROOT / "docs"):
        dirs[:] = [d for d in dirs if d not in {"plc", "_build", ".venv", "evals"}]
        pages.update(Path(directory) / f for f in files if f.endswith((".md", ".rst")))
    indexed = links(INDEX)
    errors = []
    for entry in (EXPERT / "SKILL.md", EXPERT / "references/index.md"):
        if INDEX not in links(entry):
            errors.append(f"{entry.relative_to(ROOT)}: missing link to {INDEX.name}")
    for page in sorted(pages - indexed):
        errors.append(f"{INDEX.name}: missing guide page {page.relative_to(ROOT)}")
    for target in sorted(indexed):
        if not target.is_relative_to(ROOT) or not target.is_file():
            errors.append(f"{INDEX.name}: invalid link to {target}")
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"Workspace skill indexes all {len(pages)} guide pages.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
